"""Run five real service processes with a fresh, private H2 TCP database.

Requires JDK21 and classpaths from an existing Maven test run. Never reads local
deployment credentials or connects to MySQL. All business writes target the
new memory database owned by this process. Its child processes are stopped.
"""
import argparse,concurrent.futures,csv,hashlib,json,math,os,re,secrets,socket,subprocess,time,uuid,zipfile
from datetime import datetime,timezone,timedelta
from decimal import Decimal
from pathlib import Path
from urllib import request,error,parse
import xml.etree.ElementTree as ET

R=Path(__file__).resolve().parents[1]
def classpath(module):
    for p in (R/'backend'/module/'target/surefire-reports').glob('TEST-*.xml'):
        prop=ET.parse(p).find("./properties/property[@name='java.class.path']")
        if prop is not None:return os.pathsep.join(p for p in prop.get('value').split(os.pathsep) if not p.replace('\\','/').endswith('/test-classes'))
    raise RuntimeError('Run the existing Maven tests before this script: '+module)
def port():
    with socket.socket() as s:s.bind(('127.0.0.1',0));return s.getsockname()[1]
def call(base,method,path,body=None,token=None,extra_headers=None):
    headers={'Content-Type':'application/json',**(extra_headers or {})}
    if token:headers['Authorization']='Bearer '+token
    if body and body.get('requestId'):headers['X-Request-Id']=body['requestId']
    req=request.Request(base+path,data=json.dumps(body).encode() if body is not None else None,headers=headers,method=method)
    try:
        with request.urlopen(req,timeout=15) as resp:return resp.status,json.load(resp)
    except error.HTTPError as e:return e.code,json.load(e)
def main():
    ap=argparse.ArgumentParser();ap.add_argument('--java',required=True);ap.add_argument('--work',type=Path,required=True);ap.add_argument('--out',type=Path,required=True)
    ap.add_argument('--clients',type=int,default=10);ap.add_argument('--warmup',type=int,default=60);ap.add_argument('--duration',type=int,default=120)
    ap.add_argument('--pacing',type=float,default=1.0)
    ap.add_argument('--rollback',action='store_true');ap.add_argument('--skip-performance',action='store_true')
    a=ap.parse_args();a.work.mkdir(parents=True,exist_ok=True);a.out.mkdir(parents=True,exist_ok=True)
    contract=json.loads((R/'docs/02-设计规格说明书/s4数据库设计/schema-contract.json').read_text(encoding='utf-8'))
    assert contract['schema_sha256']==hashlib.sha256((R/'deploy/sql/schema.sql').read_bytes()).hexdigest(),'Regenerate the current schema contract first'
    cp=classpath('account-service');h2=next(p for p in cp.split(os.pathsep) if re.search(r'[/\\]h2-[^/\\]+\.jar$',p))
    pmap={m:port() for m in ['user-service','account-service','transaction-service','risk-service','gateway','h2']}
    dbpassword=secrets.token_urlsafe(24);secret=secrets.token_urlsafe(36)
    url=f"jdbc:h2:tcp://127.0.0.1:{pmap['h2']}/mem:lab_{uuid.uuid4().hex};MODE=MySQL;DATABASE_TO_LOWER=TRUE;DB_CLOSE_DELAY=-1"
    procs=[];handles=[];checks=[];rows=[];running={};runtime_specs={};rollback_meta=None
    def start(cmd,name):
        h=(a.work/(name+'.log')).open('w',encoding='utf-8');handles.append(h)
        p=subprocess.Popen(cmd,cwd=a.work,stdout=h,stderr=subprocess.STDOUT,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0));procs.append(p);return p
    def java_tool(tool,params):
        r=subprocess.run([a.java,'-cp',h2,tool,*params],cwd=a.work,capture_output=True,text=True,encoding='utf-8',errors='replace')
        if r.returncode:raise RuntimeError((r.stderr+r.stdout).replace(dbpassword,'[REDACTED]').replace(secret,'[REDACTED]'))
        return r.stdout
    def check(name,ok,details,fatal=True):
        checks.append({'name':name,'passed':bool(ok),'details':details});print(name,'PASS' if ok else 'FAIL',flush=True)
        if not ok and fatal:raise AssertionError(name+': '+str(details))
    try:
        start([a.java,'-Xmx128m','-cp',h2,'org.h2.tools.Server','-tcp','-tcpPort',str(pmap['h2']),'-ifNotExists'],'h2')
        time.sleep(1)
        statements=[];indexes=[]
        for t in contract['tables']:
            defs=[]
            for c in t['columns']:
                typ=c['type'].replace(' UNSIGNED','').replace('TINYINT(1)','TINYINT')
                x=f"`{c['name']}` {typ}"+(' NOT NULL' if not c['nullable'] else '')
                if c['auto']:x+=' AUTO_INCREMENT'
                if c['default']!='无显式默认值':x+=' DEFAULT '+c['default']
                if c['onupdate']:x+=' ON UPDATE CURRENT_TIMESTAMP'
                defs.append(x)
            for k in t['keys']:
                if k.startswith('PRIMARY'):defs.append(k)
                elif k.startswith('UNIQUE KEY'):defs.append(re.sub(r'^UNIQUE KEY\s+(\w+)',r'CONSTRAINT \1 UNIQUE',k))
                else:indexes.append('CREATE INDEX '+re.sub(r'^KEY\s+', '',k).replace(' (',' ON `'+t['name']+'` (',1)+';')
            defs+=t['foreign']+t['checks'];statements.append('CREATE TABLE `'+t['name']+'` (\n'+',\n'.join(defs)+'\n);')
        seed=(R/'deploy/sql/init-data.sql').read_text(encoding='utf-8-sig')
        seed=re.sub(r'(?m)^--.*$','',seed);seed=re.sub(r'(?m)^SET NAMES[^;]+;|^USE[^;]+;','',seed)
        demo_hash=re.search(r"'\$2a\$12\$[^']+'",seed)[0]
        for i in range(a.clients):
            seed+=f"\nINSERT INTO customer(customer_id,identity_id,name,real_name_status,status) VALUES('PERF-CUS-{i}','PERF-ID-{i}','性能客户{i}','VERIFIED','NORMAL');"
            seed+=f"\nINSERT INTO credential(customer_id,username,password_hash,credential_type,status) VALUES('PERF-CUS-{i}','perf-{i}',{demo_hash},'USERNAME','NORMAL');"
            seed+=f"\nINSERT INTO account(account_id,customer_id,currency,status,book_balance,reserved_amount) VALUES('PERF-ACC-{i}','PERF-CUS-{i}','CNY','ACTIVE',50000.00,0.00);"
        schema=a.work/'isolated-schema.sql';schema.write_text('\n'.join(statements+indexes)+'\n'+seed,encoding='utf-8')
        java_tool('org.h2.tools.RunScript',['-url',url,'-user','sa','-password',dbpassword,'-script',str(schema)])
        print('private H2 initialized: 22 tables',flush=True)
        common=[ '--server.address=127.0.0.1',f'--auth.internal-token={secret}',f"--auth.user-service-url=http://127.0.0.1:{pmap['user-service']}",'--auth.verification-mode=remote']
        envprops={m.upper().replace('-','_')+'_URL':'http://127.0.0.1:'+str(pmap[m]) for m in ['user-service','account-service','transaction-service','risk-service']}
        for m,mainclass in [('user-service','com.digitalbank.user.UserServiceApplication'),('account-service','com.digitalbank.account.AccountServiceApplication'),('risk-service','com.digitalbank.risk.RiskServiceApplication'),('transaction-service','com.digitalbank.transaction.TransactionServiceApplication'),('gateway','com.digitalbank.gateway.GatewayApplication')]:
            opts=[*common,f'--server.port={pmap[m]}',*[f'--{k}={v}' for k,v in envprops.items()]]
            if m=='user-service':opts+=['--auth.verification-mode=local','--auth.credential-store=mysql',f'--auth.database.url={url}','--auth.database.username=sa',f'--auth.database.password={dbpassword}','--auth.database.driver-class-name=org.h2.Driver']
            if m not in ['user-service','gateway']:opts += [f'--spring.datasource.url={url}','--spring.datasource.username=sa',f'--spring.datasource.password={dbpassword}','--spring.datasource.driver-class-name=org.h2.Driver',"--spring.datasource.hikari.connection-init-sql=SET TIME ZONE '+08:00'",f'--account.internal-token={secret}',f'--risk.internal-token={secret}',f'--transaction.internal-token={secret}',f"--account.base-url=http://127.0.0.1:{pmap['account-service']}",f"--risk.base-url=http://127.0.0.1:{pmap['risk-service']}"]
            p=start([a.java,'-Xmx256m','-XX:ActiveProcessorCount=4','-cp',classpath(m),mainclass,*opts],m)
            running[m]=p;runtime_specs[m]=(mainclass,opts)
            deadline=time.monotonic()+60
            while time.monotonic()<deadline:
                if p.poll() is not None:raise RuntimeError(m+' exited; see private runtime log')
                try:
                    if call('http://127.0.0.1:'+str(pmap[m]),'GET','/actuator/health')[0]==200:break
                except Exception:pass
                time.sleep(.4)
            else:raise TimeoutError(m)
            print(m,'ready',flush=True)
        base='http://127.0.0.1:'+str(pmap['gateway'])
        tokens=[]
        for identity in ['UID-000001','UID-000002']:
            status,body=call(base,'POST','/api/v1/auth/login',{'identityId':identity,'password':'demo123'})
            check('login '+identity,status==200 and bool(body.get('data',{}).get('token')),{'status':status})
            tokens.append(body['data']['token'])
        def balance(account,token):
            status,b=call(base,'GET',f'/api/v1/accounts/{account}/balance',token=token)
            if status!=200:raise RuntimeError('balance '+str(status))
            return b['data']
        def entries(account,token,trade):
            status,b=call(base,'GET',f'/api/v1/accounts/{account}/fund-entries?page=1&pageSize=100&tradeNo={parse.quote(trade)}',token=token)
            return [e for e in b.get('data',{}).get('items',[]) if e.get('tradeNo')==trade] if status==200 else []
        acct='ACC_S2_001';other='ACC_S2_002'
        startbal=balance(acct,tokens[0]);check('initial invariant',Decimal(startbal['availableBalance'])==Decimal(startbal['bookBalance'])-Decimal(startbal['reservedAmount']),startbal)
        rid=str(uuid.uuid4());body={'accountId':acct,'amount':'1.00','currency':'CNY','requestId':rid}
        st,b=call(base,'POST','/api/v1/deposits',body,tokens[0]);trade=b.get('data',{}).get('tradeNo','')
        check('deposit terminal',st==200 and b.get('data',{}).get('status')=='SUCCESS',{'status':st,'tradeNo':trade})
        st,replay=call(base,'POST','/api/v1/deposits',body,tokens[0])
        check('replay original trade',st==200 and bool(trade) and replay.get('data',{}).get('tradeNo')==trade,{'tradeNo':trade})
        one=balance(acct,tokens[0]);fs=entries(acct,tokens[0],trade)
        check('deposit once with exact ledger',Decimal(one['bookBalance'])-Decimal(startbal['bookBalance'])==1 and len(fs)==1 and Decimal(fs[0]['amount'])==1,{'before':startbal,'after':one,'entries':fs})
        st,conflict=call(base,'POST','/api/v1/deposits',{**body,'amount':'2.00'},tokens[0]);check('conflict 409',st==409 and conflict.get('code')=='REQUEST_CONFLICT',{'status':st})
        check('conflict no funds',balance(acct,tokens[0])==one,{'after':one})
        for path,body,amount,label in [('/api/v1/withdrawals',{'accountId':acct},Decimal('2.00'),'withdrawal'),('/api/v1/transfers',{'payerAccountId':acct,'payeeAccountId':other},Decimal('1.00'),'internal'),('/api/v1/transfers',{'payerAccountId':acct,'externalBankCode':'ICBC','externalPayeeRef':'ISOLATED-PAYEE'},Decimal('1.00'),'external')]:
            pre=balance(acct,tokens[0]);otherpre=balance(other,tokens[1]);req={**body,'amount':str(amount),'currency':'CNY','requestId':str(uuid.uuid4())}
            st,b=call(base,'POST',path,req,tokens[0]);t=b.get('data',{}).get('tradeNo','');post=balance(acct,tokens[0]);fs=entries(acct,tokens[0],t)
            check(label+' terminal and payer',st==200 and b.get('data',{}).get('status')=='SUCCESS' and Decimal(pre['bookBalance'])-Decimal(post['bookBalance'])==amount and Decimal(post['reservedAmount'])==0 and len(fs)==1,{'status':st,'tradeNo':t,'before':pre,'after':post,'entries':fs})
            st,again=call(base,'POST',path,req,tokens[0]);check(label+' replay no funds',st==200 and bool(t) and again.get('data',{}).get('tradeNo')==t and balance(acct,tokens[0])==post,{'tradeNo':t})
            if label=='internal':
                q=balance(other,tokens[1]);efs=entries(other,tokens[1],t);check('internal payee and dual ledger',Decimal(q['bookBalance'])-Decimal(otherpre['bookBalance'])==amount and len(efs)==1,{'before':otherpre,'after':q,'payeeEntries':efs})
        perfusers=[]
        for i in range(a.clients):
            status,b=call(base,'POST','/api/v1/auth/login',{'identityId':f'PERF-ID-{i}','password':'demo123'})
            check('performance identity '+str(i),status==200 and bool(b.get('data',{}).get('token')),{'status':status})
            perfusers.append((f'PERF-ACC-{i}',b['data']['token']))
        beforeperf=[balance(ac,tok) for ac,tok in perfusers];successful_writes=[]
        def phase(name,seconds):
            deadline=time.monotonic()+seconds
            def worker(client):
                local=[];count=0;perfaccount,perftoken=perfusers[client]
                while time.monotonic()<deadline:
                    operation='balance' if count%2==0 else 'deposit';count+=1;ts=time.perf_counter();ok=False;http=0;trade=''
                    try:
                        if operation=='balance':
                            http,b=call(base,'GET',f'/api/v1/accounts/{perfaccount}/balance',token=perftoken);d=b.get('data',{});ok=http==200 and b.get('code')=='SUCCEEDED' and Decimal(d['availableBalance'])==Decimal(d['bookBalance'])-Decimal(d['reservedAmount'])
                        else:
                            http,b=call(base,'POST','/api/v1/deposits',{'accountId':perfaccount,'amount':'0.01','currency':'CNY','requestId':str(uuid.uuid4())},perftoken);d=b.get('data',{});trade=d.get('tradeNo','');ok=http==200 and b.get('code')=='SUCCEEDED' and d.get('status')=='SUCCESS' and bool(trade)
                            if ok:successful_writes.append((client,trade))
                    except Exception as e:trade=type(e).__name__
                    local.append({'phase':name,'client':client,'operation':operation,'elapsed_ms':round((time.perf_counter()-ts)*1000,3),'http':http,'passed':ok,'trade_no':trade})
                    time.sleep(a.pacing)
                return local
            print(name,'start',seconds,'seconds',flush=True)
            with concurrent.futures.ThreadPoolExecutor(max_workers=a.clients) as pool:
                for batch in pool.map(worker,range(a.clients)):rows.extend(batch)
            print(name,'complete',flush=True)
        if not a.skip_performance:phase('warmup',a.warmup);phase('measurement',a.duration)
        summary={}
        for operation in ['balance','deposit']:
            if a.skip_performance:continue
            rs=[r for r in rows if r['phase']=='measurement' and r['operation']==operation];xs=sorted(r['elapsed_ms'] for r in rs)
            p95=xs[max(0,math.ceil(len(xs)*.95)-1)] if xs else None
            summary[operation]={'samples':len(rs),'errors':sum(not r['passed'] for r in rs),'error_rate':sum(not r['passed'] for r in rs)/len(rs) if rs else None,'p95_ms':p95,'min_ms':min(xs) if xs else None,'max_ms':max(xs) if xs else None}
        afterperf=[balance(ac,tok) for ac,tok in perfusers]
        for i,(pre,post) in enumerate(zip(beforeperf,afterperf)):
            count=sum(c==i for c,t in successful_writes);expected=Decimal(pre['bookBalance'])+Decimal(count)/100
            check('performance exact balance '+str(i),Decimal(post['bookBalance'])==expected and Decimal(post['reservedAmount'])==0,{'before':pre,'after':post,'successful_writes':count})
        check('performance unique trades',len(successful_writes)==len(set(t for c,t in successful_writes)),{'successful_writes':len(successful_writes)})
        if a.rollback:
            old_revision='71b7cd8e6b42547466c91ae55138aa04ae65cbc2'
            oldzip=a.work/'risk-old-source.zip';oldroot=a.work/'old-source';oldroot.mkdir(exist_ok=True)
            subprocess.run(['git','archive','--format=zip','--output',str(oldzip),old_revision,'backend/risk-service/src/main'],cwd=R,check=True,capture_output=True)
            with zipfile.ZipFile(oldzip) as z:
                for name in z.namelist():
                    if not (oldroot/name).resolve().is_relative_to(oldroot.resolve()):raise ValueError('unsafe archive member')
                z.extractall(oldroot)
            classes=a.work/'old-risk-classes';classes.mkdir(exist_ok=True)
            sources=list((oldroot/'backend/risk-service/src/main/java').rglob('*.java'))
            compiler=Path(a.java).with_name('javac.exe' if os.name=='nt' else 'javac')
            compiled=subprocess.run([str(compiler),'-encoding','UTF-8','-cp',classpath('risk-service'),'-d',str(classes),*map(str,sources)],capture_output=True,text=True,encoding='utf-8',errors='replace')
            if compiled.returncode:raise RuntimeError(compiled.stderr)
            oldjar=a.work/'risk-service-71b7cd8.jar'
            subprocess.run([str(Path(a.java).with_name('jar.exe' if os.name=='nt' else 'jar')),'--create','--file',str(oldjar),'-C',str(classes),'.','-C',str(oldroot/'backend/risk-service/src/main/resources'),'.'],check=True,capture_output=True)
            txbase='http://127.0.0.1:'+str(pmap['transaction-service']);internal={'X-Internal-Token':secret}
            status,risklogin=call(base,'POST','/api/v1/auth/login',{'identityId':'OPS-RISK','password':'admin123'})
            check('rollback risk identity',status==200 and bool((risklogin.get('data') or {}).get('token')),{'status':status});rtoken=risklogin['data']['token']
            status,rules_before=call(base,'GET','/api/v1/risk/rules',token=rtoken);check('rollback baseline rules',status==200,{'rules':rules_before.get('data')})
            call(txbase,'POST','/internal/v1/channel/mode',{'result':'UNKNOWN'},extra_headers=internal)
            pre=balance(acct,tokens[0]);req={'accountId':acct,'amount':'0.01','currency':'CNY','requestId':str(uuid.uuid4())}
            status,pending=call(base,'POST','/api/v1/deposits',req,tokens[0]);pending_trade=(pending.get('data') or {}).get('tradeNo','')
            check('rollback pending fixture',status==200 and (pending.get('data') or {}).get('status')=='UNKNOWN' and balance(acct,tokens[0])==pre,{'tradeNo':pending_trade,'balance':pre})
            def switch_risk(cp,name):
                running['risk-service'].terminate();running['risk-service'].wait(timeout=15)
                mainclass,opts=runtime_specs['risk-service'];p=start([a.java,'-Xmx256m','-XX:ActiveProcessorCount=4','-cp',cp,mainclass,*opts],name);running['risk-service']=p
                deadline=time.monotonic()+60
                while time.monotonic()<deadline:
                    if p.poll() is not None:raise RuntimeError(name+' exited')
                    try:
                        if call('http://127.0.0.1:'+str(pmap['risk-service']),'GET','/actuator/health')[0]==200:return
                    except Exception:pass
                    time.sleep(.3)
                raise TimeoutError(name)
            dependencies=[p for p in classpath('risk-service').split(os.pathsep) if not p.replace('\\','/').endswith('/risk-service/target/classes')]
            switch_risk(os.pathsep.join([str(oldjar),*dependencies]),'old-risk-runtime')
            status,rules_old=call(base,'GET','/api/v1/risk/rules',token=rtoken)
            check('old JAR current schema compatibility',status==200 and rules_old.get('data')==rules_before.get('data'),{'oldRevision':old_revision,'rules':rules_old.get('data')})
            status,snap=call(base,'GET','/api/v1/transactions/'+pending_trade,token=tokens[0])
            check('pending survives rollback',status==200 and (snap.get('data') or {}).get('status')=='UNKNOWN' and balance(acct,tokens[0])==pre and not entries(acct,tokens[0],pending_trade),{'tradeNo':pending_trade,'status':(snap.get('data') or {}).get('status')})
            call(txbase,'POST','/internal/v1/channel/mode',{'result':'SUCCESS'},extra_headers=internal)
            deadline=time.monotonic()+35;terminal=None
            while time.monotonic()<deadline:
                status,snap=call(base,'GET','/api/v1/transactions/'+pending_trade,token=tokens[0]);terminal=(snap.get('data') or {}).get('status')
                if terminal=='SUCCESS':break
                time.sleep(1)
            post=balance(acct,tokens[0]);fs=entries(acct,tokens[0],pending_trade)
            check('pending converges once on old risk deployment',terminal=='SUCCESS' and Decimal(post['bookBalance'])-Decimal(pre['bookBalance'])==Decimal('.01') and len(fs)==1,{'tradeNo':pending_trade,'before':pre,'after':post,'entries':fs})
            switch_risk(classpath('risk-service'),'restored-risk-runtime')
            status,rules_restored=call(base,'GET','/api/v1/risk/rules',token=rtoken)
            check('roll forward keeps current rules',status==200 and rules_restored.get('data')==rules_before.get('data'),{'rules':rules_restored.get('data')})
            finalreq={'accountId':acct,'amount':'0.01','currency':'CNY','requestId':str(uuid.uuid4())}
            status,final=call(base,'POST','/api/v1/deposits',finalreq,tokens[0]);fbal=balance(acct,tokens[0])
            check('roll forward deposit',status==200 and (final.get('data') or {}).get('status')=='SUCCESS' and Decimal(fbal['bookBalance'])-Decimal(post['bookBalance'])==Decimal('.01'),{'status':status,'tradeNo':(final.get('data') or {}).get('tradeNo'),'balance':fbal})
            rollback_meta={'old_revision':old_revision,'old_jar_sha256':hashlib.sha256(oldjar.read_bytes()).hexdigest(),'current_revision':subprocess.check_output(['git','rev-parse','HEAD'],cwd=R,text=True).strip(),'scope':'risk-service old-JAR rollback and roll-forward against the same isolated current 22-table H2 schema; other services stay current; pending deposit preserved and converged','configuration':'same explicit private datasource, service ports and internal authentication; secrets not included','pending_trade_no':pending_trade}
        for operation,s in summary.items():check('NFR04 '+operation,bool(s['samples']) and s['errors']==0 and s['p95_ms']<=2000,s,fatal=False)
        result={'executed_at':datetime.now(timezone(timedelta(hours=8))).isoformat(),'baseline':subprocess.check_output(['git','rev-parse','HEAD'],cwd=R,text=True).strip(),'environment':'Windows; JDK21; five real services + gateway routing; private H2 TCP in MySQL mode; converted current 22-table DDL; no MySQL','clients':a.clients,'warmup_seconds':a.warmup,'measurement_seconds':a.duration,'pacing_seconds':a.pacing,'java_max_heap_per_service_mb':256,'active_processors_per_service':4,'scope':'distinct customer identities and separate accounts, concurrent clients alternating balance queries and 0.01 deposits; no browser or old-JAR rollback','scenarios':summary,'checks':checks,'passed':all(c['passed'] for c in checks)}
        result['performance_executed']=not a.skip_performance;result['rollback']=rollback_meta
        if a.rollback:result['scope']=rollback_meta['scope']
        (a.out/'isolated-results.json').write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8')
        if rows:
            with (a.out/'isolated-requests.csv').open('w',newline='',encoding='utf-8-sig') as h:
                writer=csv.DictWriter(h,fieldnames=list(rows[0]));writer.writeheader();writer.writerows(rows)
        (a.out/'isolated-error.json').unlink(missing_ok=True)
        return 0 if result['passed'] else 1
    except Exception as exc:
        (a.out/'isolated-error.json').write_text(json.dumps({'error':str(exc),'checks':checks,'rows':len(rows)},ensure_ascii=False,indent=2),encoding='utf-8')
        if rows:
            with (a.out/'isolated-requests.csv').open('w',newline='',encoding='utf-8-sig') as h:
                writer=csv.DictWriter(h,fieldnames=list(rows[0]));writer.writeheader();writer.writerows(rows)
        raise
    finally:
        for p in reversed(procs):
            if p.poll() is None:
                p.terminate()
                try:p.wait(timeout=10)
                except subprocess.TimeoutExpired:p.kill();p.wait()
        for h in handles:h.close()

if __name__=='__main__':raise SystemExit(main())
