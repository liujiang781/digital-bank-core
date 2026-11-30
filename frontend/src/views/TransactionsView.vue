<script setup>
// 交易记录页（UC-TR-05 列表形态）
// 非终态（PROCESSING/UNKNOWN/RECOVERING）交易可点击"查询状态"触发渠道核对收敛。
import { computed, onMounted, reactive, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import {
  listTransactions, getTransaction, getReceipt, reconcileTrade, recoverTrade
} from '../api/transaction'
import { listAccounts, getFundEntries } from '../api/account'
import {
  statusLabel,
  statusTagType,
  isFinalStatus,
  businessTypeLabel
} from '../utils/status'
import { formatAmount } from '../utils/money'
import { useSessionStore } from '../stores/session'

const session = useSessionStore()

// 后台身份（运营/风控）查交易必须带查询原因，服务端会写入审计。
// 这里只按角色判断，不依赖 accountScope：旧会话可能没有该字段，
// 若判成 false 会在挂载时自动查询而被服务端拒绝，重新出现弹错。
// 角色判 true 但服务端按普通客户处理时，多传的 reason 会被忽略，不影响结果。
const isBackOffice = computed(() => {
  const roles = session.roles || []
  return roles.includes('OPERATIONS') || roles.includes('RISK')
})

const loading = ref(false)
const rows = reactive({ items: [], total: 0, page: 1, pageSize: 20 })
const filters = reactive({ businessType: '', status: '', reason: '' })
const checking = reactive({})

// 后台身份的详情/回单/流水查询都要带查询原因，服务端会写审计。
// 没填原因就先提示，不发请求，避免服务端拒绝后弹错。
function queryParams() {
  if (!isBackOffice.value) return {}
  if (!filters.reason.trim()) {
    ElMessage.warning('请先填写查询原因，再点击查询')
    return null
  }
  return { reason: filters.reason.trim() }
}

// UC-TR-07 交易回单
const receiptVisible = ref(false)
const receipt = ref(null)
const receiptLoading = ref(false)

// UC-TR-06 按交易号查看对应账户资金流水
const entriesVisible = ref(false)
const entriesLoading = ref(false)
const entriesRows = ref([])
const entriesTradeNo = ref('')

// UC-TR-08 核对 / UC-TR-09 恢复（运营授权，后端校验角色）
const actionLoading = reactive({})

async function showReceipt(tradeNo) {
  const params = queryParams()
  if (params === null) return
  receiptLoading.value = true
  try {
    const res = await getReceipt(tradeNo, params)
    if (res.code === 'SUCCEEDED') {
      receipt.value = res.data
      receiptVisible.value = true
    } else {
      ElMessage.error(res.message || '回单生成失败')
    }
  } catch (e) {
    ElMessage.error(e.message || '网络异常')
  } finally {
    receiptLoading.value = false
  }
}

async function doAction(tradeNo, kind) {
  const label = kind === 'reconcile' ? '核对待确认交易' : '重试资金恢复'
  let reason = ''
  try {
    const answer = await ElMessageBox.prompt(
      `${label}：${tradeNo}。请输入操作原因（必填，将写入审计）。`,
      label,
      { confirmButtonText: '确认', cancelButtonText: '取消', inputValidator: (v) => !!v?.trim() || '原因不能为空' }
    )
    reason = answer.value
  } catch {
    return
  }
  actionLoading[tradeNo + kind] = true
  try {
    const api = kind === 'reconcile' ? reconcileTrade : recoverTrade
    const res = await api(tradeNo, { reason, requestId: crypto.randomUUID() })
    if (res.code === 'SUCCEEDED') {
      ElMessage.success(`${label}成功：${res.data?.status || '已提交'}`)
      await load()
    } else {
      ElMessage.error(res.message || `${label}失败`)
    }
  } catch (e) {
    ElMessage.error(e.message || '网络异常')
  } finally {
    actionLoading[tradeNo + kind] = false
  }
}

// 后端 transaction 表只记发起方的原单，收款方查不到交易记录。
// 收款方的入账在资金流水里，用「我收到的款项」标签单独展示。
const tab = ref('initiated')

const statusOptions = [
  'ACCEPTED', 'REJECTED', 'PROCESSING', 'UNKNOWN', 'SUCCESS', 'RECOVERING', 'FAILED'
]

// 收款记录：从本人所有账户的资金流水里取入账（CREDIT）记录。
// 逐页读取直到该账户流水取完，不再只读前 100 条、也不用本地截断掩盖超出部分。
async function loadReceived() {
  loading.value = true
  try {
    const accRes = await listAccounts({ page: 1, pageSize: 100 })
    if (accRes.code !== 'SUCCEEDED') {
      ElMessage.error(accRes.message || '账户查询失败')
      return
    }
    const accounts = accRes.data.items || []
    const all = []
    // 后端分页上限为 100，超过会被判为分页参数不合法。
    const pageSize = 100
    for (const acc of accounts) {
      for (let page = 1; page <= 200; page += 1) {
        const res = await getFundEntries(acc.accountId, { page, pageSize })
        if (res.code !== 'SUCCEEDED') break
        const items = res.data?.items || []
        for (const e of items) {
          if (e.direction !== 'CREDIT') continue
          all.push({
            tradeNo: e.tradeNo,
            accountId: acc.accountId,
            businessType: e.entryRole === 'TRANSFER_IN' ? 'INTERNAL_TRANSFER' : 'DEPOSIT',
            status: 'SUCCESS',
            amount: e.amount,
            createdAt: e.occurredAt,
            roleLabel: e.entryRole === 'TRANSFER_IN' ? '转入' : '存入'
          })
        }
        const total = Number(res.data?.total ?? 0)
        if (items.length < pageSize) break
        if (total > 0 && page * pageSize >= total) break
      }
    }
    let filtered = all
    if (filters.businessType) filtered = filtered.filter((x) => x.businessType === filters.businessType)
    filtered.sort((a, b) => String(b.createdAt).localeCompare(String(a.createdAt)))
    rows.total = filtered.length
    rows.items = filtered.slice((rows.page - 1) * rows.pageSize, rows.page * rows.pageSize)
  } catch (e) {
    ElMessage.error(e.message || '网络异常')
  } finally {
    loading.value = false
  }
}

async function load(notify = false) {
  if (tab.value === 'received') return loadReceived()
  // 后台身份查询是审计动作：没有查询原因就不发请求，避免服务端拒绝后弹错。
  if (isBackOffice.value && !filters.reason.trim()) {
    if (notify === true) ElMessage.warning('请先填写查询原因，再点击查询')
    return
  }
  loading.value = true
  try {
    const params = {
      page: rows.page,
      pageSize: rows.pageSize
    }
    if (filters.businessType) params.businessType = filters.businessType
    if (filters.status) params.status = filters.status
    if (isBackOffice.value) params.reason = filters.reason.trim()
    const res = await listTransactions(params)
    if (res.code === 'SUCCEEDED') {
      rows.items = res.data.items || []
      rows.total = res.data.total || 0
    } else {
      ElMessage.error(res.message || '查询失败')
    }
  } catch (e) {
    ElMessage.error(e.message || '网络异常')
  } finally {
    loading.value = false
  }
}

// 查询最新状态：客户触发的查询还会发起一次渠道核对（帮助 UNKNOWN/RECOVERING 收敛）
async function checkStatus(tradeNo) {
  const params = queryParams()
  if (params === null) return
  checking[tradeNo] = true
  try {
    const res = await getTransaction(tradeNo, params)
    if (res.code === 'SUCCEEDED' || res.data) {
      ElMessage.success(`${tradeNo}：${statusLabel(res.data?.status)}（${res.message || '已查询'}）`)
      await load()
    } else {
      ElMessage.error(res.message || '查询失败')
    }
  } catch (e) {
    ElMessage.error(e.message || '网络异常')
  } finally {
    checking[tradeNo] = false
  }
}

// 用详情返回的 accountId 和 tradeNo 打开该笔交易对应的账户资金流水（BR-19）。
// 后台身份同样要带查询原因，账户服务会把账户、交易号和原因写进审计。
async function showEntries(tradeNo) {
  const params = queryParams()
  if (params === null) return
  entriesTradeNo.value = tradeNo
  entriesRows.value = []
  entriesVisible.value = true
  entriesLoading.value = true
  try {
    const detail = await getTransaction(tradeNo, params)
    const accountId = detail.data?.accountId
    if (!accountId) {
      ElMessage.error(detail.message || '交易详情未返回账户编号')
      return
    }
    const res = await getFundEntries(accountId, { ...params, tradeNo, page: 1, pageSize: 50 })
    if (res.code === 'SUCCEEDED') entriesRows.value = res.data?.items || []
    else ElMessage.error(res.message || '流水查询失败')
  } catch (e) {
    ElMessage.error(e.message || '网络异常')
  } finally {
    entriesLoading.value = false
  }
}

// 交易原单只记录发起方金额（正数），按业务类型判断收支方向：
// 取款和两类转账是出账，显示负号；存款显示正号。收款记录一律正号。
function amountSign(row) {
  if (tab.value === 'received') return '+'
  const outgoing = ['WITHDRAWAL', 'INTERNAL_TRANSFER', 'EXTERNAL_TRANSFER']
  return outgoing.includes(row.businessType) ? '-' : '+'
}

function search() {
  rows.page = 1
  load(true)
}

// 标签切换：后台身份在未填原因时直接清空，不弹提示也不发请求。
function onTabChange() {
  rows.page = 1
  if (tab.value === 'initiated' && isBackOffice.value && !filters.reason.trim()) {
    rows.items = []
    rows.total = 0
    return
  }
  load()
}

onMounted(() => {
  // 后台身份必须有查询原因才查询，挂载时先不自动发请求。
  if (!isBackOffice.value) load()
})
</script>

<template>
  <div class="page">
    <h2 class="page-title">交易记录</h2>

    <el-card class="card-block" shadow="never">
      <!-- 「我收到的款项」只对客户有意义：后台身份的个人账户列表是授权范围账户，
           会把别人的入账显示成自己的收款，所以后台不显示该标签。 -->
      <el-tabs v-if="!isBackOffice" v-model="tab" style="margin-bottom: 12px" @tab-change="onTabChange">
        <el-tab-pane label="我发起的交易" name="initiated" />
        <el-tab-pane label="我收到的款项" name="received" />
      </el-tabs>

      <div v-if="isBackOffice" class="backoffice-hint">
        当前为后台账户：查询需要填写原因并写入审计，结果按账户授权范围返回。
      </div>

      <div class="filters">
        <el-select v-model="filters.businessType" placeholder="业务类型" clearable style="width: 160px">
          <el-option value="DEPOSIT" label="存款" />
          <el-option value="WITHDRAWAL" label="取款" />
          <el-option value="INTERNAL_TRANSFER" label="本行转账" />
          <el-option value="EXTERNAL_TRANSFER" label="跨行转账" />
        </el-select>
        <el-select
          v-if="tab === 'initiated'"
          v-model="filters.status"
          placeholder="交易状态"
          clearable
          style="width: 160px"
        >
          <el-option v-for="s in statusOptions" :key="s" :value="s" :label="statusLabel(s)" />
        </el-select>
        <el-input
          v-if="isBackOffice && tab === 'initiated'"
          v-model="filters.reason"
          placeholder="查询原因（后台必填）"
          clearable
          style="width: 240px"
          @keyup.enter="search"
        />
        <el-button type="primary" @click="search">查询</el-button>
      </div>

      <el-table
        :data="rows.items"
        v-loading="loading"
        stripe
        :empty-text="isBackOffice && tab === 'initiated' && !filters.reason.trim() ? '填写查询原因后点击查询' : '暂无数据'"
      >
        <el-table-column prop="tradeNo" label="交易号" min-width="170" show-overflow-tooltip />
        <el-table-column label="业务类型" width="110">
          <template #default="{ row }">{{ businessTypeLabel(row.businessType) }}</template>
        </el-table-column>
        <el-table-column label="入账账户" width="130">
          <template #default="{ row }">{{ row.accountId || '—' }}</template>
        </el-table-column>
        <el-table-column label="状态/类型" width="110">
          <template #default="{ row }">
            <el-tag v-if="tab === 'initiated'" :type="statusTagType(row.status)">
              {{ statusLabel(row.status) }}
            </el-tag>
            <el-tag v-else type="success">{{ row.roleLabel }}</el-tag>
          </template>
        </el-table-column>
        <el-table-column label="金额" width="140" align="right">
          <template #default="{ row }">
            <span :class="amountSign(row) === '-' ? 'amt-out' : 'amt-in'">
              {{ amountSign(row) }}{{ formatAmount(row.amount) }}
            </span>
          </template>
        </el-table-column>
        <el-table-column prop="createdAt" label="时间" min-width="170" />
        <el-table-column v-if="tab === 'initiated'" label="操作" width="330" fixed="right">
          <template #default="{ row }">
            <el-button
              v-if="!isFinalStatus(row.status)"
              size="small"
              type="primary"
              :loading="checking[row.tradeNo]"
              @click="checkStatus(row.tradeNo)"
            >
              查询状态
            </el-button>
            <el-button
              v-if="row.status === 'SUCCESS'"
              size="small"
              :loading="receiptLoading && receipt?.tradeNo === row.tradeNo"
              @click="showReceipt(row.tradeNo)"
            >
              回单
            </el-button>
            <el-button
              v-if="row.status === 'UNKNOWN'"
              size="small"
              :loading="actionLoading[row.tradeNo + 'reconcile']"
              @click="doAction(row.tradeNo, 'reconcile')"
            >
              核对
            </el-button>
            <el-button
              v-if="row.status === 'RECOVERING'"
              size="small"
              :loading="actionLoading[row.tradeNo + 'recover']"
              @click="doAction(row.tradeNo, 'recover')"
            >
              恢复
            </el-button>
            <el-button
              size="small"
              :loading="entriesLoading && entriesTradeNo === row.tradeNo"
              @click="showEntries(row.tradeNo)"
            >
              流水
            </el-button>
          </template>
        </el-table-column>
      </el-table>

      <el-pagination
        v-model:current-page="rows.page"
        :page-size="rows.pageSize"
        :total="rows.total"
        layout="total, prev, pager, next"
        style="margin-top: 12px; justify-content: flex-end"
        @current-change="load"
      />
    </el-card>

    <!-- UC-TR-07 交易回单（模拟凭证） -->
    <el-dialog v-model="receiptVisible" title="交易回单（教学模拟）" width="480px">
      <div v-if="receipt" class="receipt-box">
        <div class="receipt-no">{{ receipt.receiptNo }}</div>
        <el-descriptions :column="1" border>
          <el-descriptions-item label="交易号">{{ receipt.tradeNo }}</el-descriptions-item>
          <el-descriptions-item label="业务类型">{{ businessTypeLabel(receipt.businessType) }}</el-descriptions-item>
          <el-descriptions-item label="状态">{{ statusLabel(receipt.status) }}</el-descriptions-item>
          <el-descriptions-item label="金额">{{ formatAmount(receipt.amount) }} {{ receipt.currency }}</el-descriptions-item>
          <el-descriptions-item label="账户">{{ receipt.accountId }}</el-descriptions-item>
          <el-descriptions-item label="渠道凭证">{{ receipt.channelEvidenceId || '—' }}</el-descriptions-item>
          <el-descriptions-item label="完成时间">{{ receipt.completedAt || '—' }}</el-descriptions-item>
          <el-descriptions-item label="签发时间">{{ receipt.issuedAt || '—' }}</el-descriptions-item>
        </el-descriptions>
        <div v-if="receipt.notice" class="receipt-notice">{{ receipt.notice }}</div>
      </div>
      <template #footer>
        <el-button @click="receiptVisible = false">关闭</el-button>
      </template>
    </el-dialog>

    <!-- UC-TR-06 该笔交易对应的账户资金流水 -->
    <el-dialog v-model="entriesVisible" :title="`资金流水 · ${entriesTradeNo}`" width="760px">
      <el-table :data="entriesRows" v-loading="entriesLoading" stripe empty-text="该交易暂无资金流水">
        <el-table-column prop="entryId" label="流水编号" min-width="150" show-overflow-tooltip />
        <el-table-column prop="tradeNo" label="交易号" min-width="150" show-overflow-tooltip />
        <el-table-column prop="entryRole" label="角色" width="140" />
        <el-table-column prop="direction" label="方向" width="90" />
        <el-table-column label="金额" width="120" align="right">
          <template #default="{ row }">{{ formatAmount(row.amount) }}</template>
        </el-table-column>
        <el-table-column label="记账后余额" width="130" align="right">
          <template #default="{ row }">{{ row.bookBalanceAfter ? formatAmount(row.bookBalanceAfter) : '—' }}</template>
        </el-table-column>
        <el-table-column prop="occurredAt" label="时间" min-width="170" />
      </el-table>
      <template #footer>
        <el-button @click="entriesVisible = false">关闭</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<style scoped>
.filters {
  display: flex;
  gap: 12px;
  margin-bottom: 12px;
}
.amt-in {
  color: var(--el-color-success);
  font-weight: 600;
}
.amt-out {
  color: var(--el-color-danger);
  font-weight: 600;
}
.backoffice-hint {
  margin-bottom: 12px;
  padding: 8px 12px;
  border-radius: 6px;
  background: var(--bg-page);
  font-size: 12px;
  color: var(--text-muted);
}
.receipt-box {
  padding: 4px 0;
}
.receipt-no {
  text-align: center;
  font-family: Consolas, Menlo, monospace;
  font-size: 15px;
  font-weight: 600;
  color: var(--brand-primary);
  margin-bottom: 14px;
  letter-spacing: 1px;
}
.receipt-notice {
  margin-top: 12px;
  padding: 10px 12px;
  background: var(--bg-page);
  border-radius: 6px;
  font-size: 12px;
  color: var(--text-muted);
}
</style>
