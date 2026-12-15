<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { assetApi, downloadApi, taskApi } from '../../api'
import {
  ApiError,
  PASSWORD_REQUIRED_EVENT,
  SESSION_EXPIRED_EVENT,
  resolveFileUrl,
  triggerDownload,
} from '../../api/client'
import type { Asset, DownloadHistoryItem, PreviewResult, Task, TaskDetail } from '../../api/types'
import { makeRequestId } from '../../composables/useUpload'
import { useToast } from '../../composables/useToast'
import { useSession } from '../../stores/session'
import { assetTypeLabel, categoryLabel, formatBytes, formatDateTime } from '../../utils/format'
import AssetPreviewModal from '../../components/ui/AssetPreviewModal.vue'
import BaseIcon from '../../components/ui/BaseIcon.vue'
import BaseModal from '../../components/ui/BaseModal.vue'
import BrandMark from '../../components/ui/BrandMark.vue'
import ChangePasswordModal from '../../components/ui/ChangePasswordModal.vue'
import EmptyState from '../../components/ui/EmptyState.vue'
import PackageContents from '../../components/ui/PackageContents.vue'
import PaginationBar from '../../components/ui/PaginationBar.vue'

const router = useRouter()
const route = useRoute()
const { success, error: toastError } = useToast()
const { state, mustChangePassword, logout, clearSession, markPasswordRequired } = useSession()

const isEmployee = computed(() => state.user?.role === 'EMPLOYEE')
const isReview = computed(() => state.user?.role === 'REVIEW')
const displayName = computed(
  () => state.user?.displayName || state.user?.username || state.user?.phone || '员工',
)
const storeName = computed(() => state.user?.storeName || (isReview.value ? '审核预览' : '门店员工'))
const initial = computed(() => displayName.value.trim().charAt(0).toUpperCase() || 'U')

type StaffPage = 'tasks' | 'assets' | 'downloads'
const staffPages: Array<{ key: StaffPage; label: string; icon: string; path: string }> = [
  { key: 'tasks', label: '任务', icon: 'clipboard', path: '/staff/tasks' },
  { key: 'assets', label: '素材', icon: 'image', path: '/staff/assets' },
  { key: 'downloads', label: '下载', icon: 'download', path: '/staff/downloads' },
]
const activePage = computed<StaffPage>(() => {
  if (route.name === 'staff-assets') return 'assets'
  if (route.name === 'staff-downloads') return 'downloads'
  return 'tasks'
})

function goPage(path: string) {
  if (route.path !== path) void router.push(path)
}

const passwordOpen = ref(false)
const loggingOut = ref(false)

/* ---------------- 任务 ---------------- */

const TASK_PAGE_SIZE = 10
const tasks = ref<Task[]>([])
const taskTotal = ref(0)
const taskPage = ref(1)
const taskKeyword = ref('')
const taskStatus = ref<'' | 'UNCLAIMED' | 'CLAIMED' | 'EXPIRED'>('')
const taskLoading = ref(false)
const taskError = ref('')
const claimingId = ref('')
const taskStatusOptions = [
  { value: '' as const, label: '进行中' },
  { value: 'UNCLAIMED' as const, label: '待领取' },
  { value: 'CLAIMED' as const, label: '已领取' },
  { value: 'EXPIRED' as const, label: '已过期' },
]

const taskDetailOpen = ref(false)
const taskDetailId = ref('')
const activeTask = ref<TaskDetail | null>(null)
const taskDetailLoading = ref(false)
const taskDetailError = ref('')
const downloadingAssetId = ref('')

let taskSeq = 0
let taskTimer: number | undefined

async function loadTasks() {
  if (mustChangePassword.value || isReview.value) {
    tasks.value = []
    taskTotal.value = 0
    return
  }
  const seq = ++taskSeq
  taskLoading.value = true
  taskError.value = ''
  try {
    const res = await taskApi.list({
      page: taskPage.value,
      pageSize: TASK_PAGE_SIZE,
      keyword: taskKeyword.value,
      claimStatus: taskStatus.value,
    })
    if (seq !== taskSeq) return
    tasks.value = res.items
    taskTotal.value = res.total
  } catch (error) {
    if (seq !== taskSeq) return
    taskError.value = errorText(error)
  } finally {
    if (seq === taskSeq) taskLoading.value = false
  }
}

function setTaskStatus(value: '' | 'UNCLAIMED' | 'CLAIMED' | 'EXPIRED') {
  if (taskStatus.value === value) return
  window.clearTimeout(taskTimer)
  taskStatus.value = value
  taskPage.value = 1
  void loadTasks()
}

function onTaskPage(page: number) {
  taskPage.value = page
  void loadTasks()
}

function taskBadge(task: Task): { label: string; className: string } {
  if (task.expired) return { label: '已过期', className: 'badge badge-neutral' }
  if (task.claimed) return { label: '已领取', className: 'badge badge-success' }
  return { label: '待领取', className: 'badge badge-brand' }
}

async function loadTaskDetail() {
  if (!taskDetailId.value) return
  activeTask.value = null
  taskDetailError.value = ''
  taskDetailLoading.value = true
  try {
    activeTask.value = await taskApi.detail(taskDetailId.value)
  } catch (error) {
    taskDetailError.value = errorText(error)
  } finally {
    taskDetailLoading.value = false
  }
}

function openTask(task: Task) {
  taskDetailId.value = task.id
  taskDetailOpen.value = true
  void loadTaskDetail()
}

function closeTaskDetail() {
  taskDetailOpen.value = false
  taskDetailId.value = ''
  activeTask.value = null
  taskDetailError.value = ''
}

async function claimTask(task: Task) {
  if (claimingId.value || !isEmployee.value) return
  claimingId.value = task.id
  try {
    const result = await taskApi.claim(task.id)
    task.claimed = true
    task.claimedAt = result.claimedAt
    task.claimCount += 1
    if (activeTask.value?.id === task.id) {
      activeTask.value.claimed = true
      activeTask.value.claimedAt = result.claimedAt
      activeTask.value.claimCount += 1
    }
    success('领取成功，现在可以下载活动素材了')
  } catch (error) {
    toastError(errorText(error))
    if (error instanceof ApiError && error.code === 'TASK_EXPIRED') {
      void loadTasks()
    }
  } finally {
    claimingId.value = ''
  }
}

const detailAsset = computed(() => activeTask.value?.activityAsset ?? null)
const canDownloadPackage = computed(
  () =>
    isEmployee.value &&
    detailAsset.value?.available === true &&
    (activeTask.value?.claimed === true || activeTask.value?.expired === true),
)

async function downloadTaskPackage() {
  const asset = detailAsset.value
  if (!asset || downloadingAssetId.value || !isEmployee.value) return
  downloadingAssetId.value = asset.assetId
  try {
    const requestId = makeRequestId('download')
    const result = await assetApi.download(asset.assetId, { requestId })
    triggerDownload(result.url, result.filename)
    await loadDownloads()
    success('已开始下载')
  } catch (error) {
    toastError(errorText(error))
  } finally {
    downloadingAssetId.value = ''
  }
}

/* ---------------- 素材库 ---------------- */

const ASSET_PAGE_SIZE = 16
const CATEGORY_OPTIONS = [
  { value: 'IMAGE', label: '图片素材' },
  { value: 'VIDEO', label: '视频素材' },
  { value: 'COMPANY', label: '公司素材' },
  { value: 'CAMPAIGN', label: '活动素材' },
]

const assets = ref<Asset[]>([])
const assetTotal = ref(0)
const assetPage = ref(1)
const assetKeyword = ref('')
const assetCategory = ref('')
const assetType = ref('')
const assetLoading = ref(false)
const assetError = ref('')
const thumbs = ref<Record<string, string>>({})

const assetDetailOpen = ref(false)
const assetDetail = ref<Asset | null>(null)
const assetDetailLoading = ref(false)
const assetDetailError = ref('')
const assetPreview = ref<PreviewResult | null>(null)
const assetPreviewLoading = ref(false)
const assetPreviewError = ref('')
const fullPreviewOpen = ref(false)

let assetSeq = 0
let thumbSeq = 0
let assetTimer: number | undefined

async function loadThumbs(items: Asset[]) {
  const seq = ++thumbSeq
  const previewIds = new Map<string, string>()
  for (const item of items) {
    if (item.assetType === 'ARCHIVE') {
      if (item.cover) previewIds.set(item.assetId, item.cover.assetId)
    } else {
      previewIds.set(item.assetId, item.assetId)
    }
  }
  if (previewIds.size === 0) {
    thumbs.value = {}
    return
  }
  try {
    const res = await assetApi.previews([...new Set(previewIds.values())])
    if (seq !== thumbSeq) return
    const byId: Record<string, string> = {}
    for (const item of res.items) {
      if ('url' in item) {
        byId[item.assetId] = resolveFileUrl(item.thumbnailUrl || item.url)
      }
    }
    const next: Record<string, string> = {}
    for (const [targetId, sourceId] of previewIds) {
      if (byId[sourceId]) next[targetId] = byId[sourceId]
    }
    thumbs.value = next
  } catch {
    if (seq !== thumbSeq) return
    // 缩略图失败只影响观感，列表本身照常展示图标占位
    thumbs.value = {}
  }
}

async function loadAssets() {
  if (mustChangePassword.value || isReview.value) {
    assets.value = []
    assetTotal.value = 0
    thumbs.value = {}
    return
  }
  const seq = ++assetSeq
  assetLoading.value = true
  assetError.value = ''
  try {
    const res = await assetApi.list({
      page: assetPage.value,
      pageSize: ASSET_PAGE_SIZE,
      keyword: assetKeyword.value,
      categoryCode: assetCategory.value || undefined,
      assetType: assetType.value || undefined,
    })
    if (seq !== assetSeq) return
    assets.value = res.items
    assetTotal.value = res.total
    void loadThumbs(res.items)
  } catch (error) {
    if (seq !== assetSeq) return
    assetError.value = errorText(error)
  } finally {
    if (seq === assetSeq) assetLoading.value = false
  }
}

function onAssetPage(page: number) {
  assetPage.value = page
  void loadAssets()
}

function resetAssetPageAndLoad() {
  window.clearTimeout(assetTimer)
  assetPage.value = 1
  void loadAssets()
}

async function openAsset(asset: Asset) {
  assetDetailOpen.value = true
  assetDetail.value = null
  assetPreview.value = null
  assetPreviewError.value = ''
  assetDetailError.value = ''
  assetDetailLoading.value = true
  try {
    const detail = await assetApi.detail(asset.assetId)
    assetDetail.value = detail
    if (detail.assetType !== 'ARCHIVE' && isEmployee.value) {
      assetPreviewLoading.value = true
      try {
        assetPreview.value = await assetApi.preview(detail.assetId)
      } catch (error) {
        assetPreviewError.value = errorText(error)
      } finally {
        assetPreviewLoading.value = false
      }
    }
  } catch (error) {
    assetDetailError.value = errorText(error)
  } finally {
    assetDetailLoading.value = false
  }
}

function closeAssetDetail() {
  assetDetailOpen.value = false
  assetDetail.value = null
  assetPreview.value = null
  assetPreviewError.value = ''
  fullPreviewOpen.value = false
}

const previewSrc = computed(() =>
  assetPreview.value ? resolveFileUrl(assetPreview.value.url) : '',
)
const previewIsVideo = computed(() => assetPreview.value?.mimeType.startsWith('video/') === true)

async function downloadAsset() {
  const asset = assetDetail.value
  if (!asset || !isEmployee.value || downloadingAssetId.value) return
  downloadingAssetId.value = asset.assetId
  try {
    const requestId = makeRequestId('download')
    const result = await assetApi.download(asset.assetId, { requestId })
    triggerDownload(result.url, result.filename)
    await loadDownloads()
    success('已开始下载')
  } catch (error) {
    toastError(errorText(error))
  } finally {
    downloadingAssetId.value = ''
  }
}

/* ---------------- 下载记录（服务端） ---------------- */

const DOWNLOAD_PAGE_SIZE = 12
const downloads = ref<DownloadHistoryItem[]>([])
const downloadTotal = ref(0)
const downloadPage = ref(1)
const downloadKeyword = ref('')
const downloadLoading = ref(false)
const downloadError = ref('')
const downloadingHistoryId = ref('')

let downloadSeq = 0
let downloadTimer: number | undefined

async function loadDownloads() {
  if (mustChangePassword.value) return
  if (isReview.value) {
    downloads.value = []
    downloadTotal.value = 0
    downloadLoading.value = false
    downloadError.value = ''
    return
  }
  const seq = ++downloadSeq
  downloadLoading.value = true
  downloadError.value = ''
  try {
    const res = await downloadApi.list({
      page: downloadPage.value,
      pageSize: DOWNLOAD_PAGE_SIZE,
      keyword: downloadKeyword.value,
    })
    if (seq !== downloadSeq) return
    downloads.value = res.items
    downloadTotal.value = res.total
  } catch (error) {
    if (seq !== downloadSeq) return
    downloadError.value = errorText(error)
  } finally {
    if (seq === downloadSeq) downloadLoading.value = false
  }
}

function onDownloadPage(page: number) {
  downloadPage.value = page
  void loadDownloads()
}

function downloadIcon(record: DownloadHistoryItem): string {
  if (record.assetType === 'VIDEO' || record.mimeType?.startsWith('video/')) return 'video'
  if (record.assetType === 'IMAGE' || record.mimeType?.startsWith('image/')) return 'image'
  return 'archive'
}

function downloadSourceLabel(record: DownloadHistoryItem): string {
  return record.taskId ? '任务素材' : '素材库'
}

function downloadSize(record: DownloadHistoryItem): string {
  return record.fileSize ? formatBytes(record.fileSize) : '—'
}

async function redownload(record: DownloadHistoryItem) {
  if (downloadingHistoryId.value) return
  downloadingHistoryId.value = record.assetId
  try {
    const requestId = makeRequestId('download')
    const result = await assetApi.download(record.assetId, { requestId })
    triggerDownload(result.url, result.filename)
    success('已开始下载')
    await loadDownloads()
  } catch (error) {
    toastError(errorText(error))
  } finally {
    downloadingHistoryId.value = ''
  }
}

/* ---------------- 通用 ---------------- */

function errorText(error: unknown): string {
  if (error instanceof ApiError) {
    if (error.status === 403 && error.code === 'FORBIDDEN') {
      return '该素材属于任务素材，请先在任务中心领取对应任务后再下载'
    }
    if (error.code === 'PASSWORD_CHANGE_REQUIRED') return '请先修改初始密码'
    if (error.code === 'ACCOUNT_DISABLED') return '账号已停用，请联系管理员'
    if (error.status === 401) return '登录状态已失效，请重新登录'
    return error.message
  }
  return error instanceof Error ? error.message : '操作失败，请重试'
}

async function refreshAll() {
  await Promise.all([loadTasks(), loadAssets()])
  loadDownloads()
}

async function onPasswordChanged() {
  await refreshAll()
}

async function handleLogout() {
  if (loggingOut.value) return
  loggingOut.value = true
  try {
    await logout()
    await router.replace('/login')
  } finally {
    loggingOut.value = false
  }
}

function onSessionExpired() {
  clearSession()
  void router.replace('/login')
}

function onPasswordRequired() {
  markPasswordRequired()
}

watch(taskKeyword, () => {
  window.clearTimeout(taskTimer)
  taskTimer = window.setTimeout(() => {
    taskPage.value = 1
    void loadTasks()
  }, 300)
})

watch(assetKeyword, () => {
  window.clearTimeout(assetTimer)
  assetTimer = window.setTimeout(resetAssetPageAndLoad, 300)
})

watch(downloadKeyword, () => {
  window.clearTimeout(downloadTimer)
  downloadTimer = window.setTimeout(() => {
    downloadPage.value = 1
    void loadDownloads()
  }, 300)
})

watch(activePage, (page) => {
  if (page === 'downloads') {
    void loadDownloads()
    return
  }
  if (mustChangePassword.value) return
  if (page === 'tasks' && tasks.value.length === 0) void loadTasks()
  if (page === 'assets' && assets.value.length === 0) void loadAssets()
})

onMounted(() => {
  window.addEventListener(PASSWORD_REQUIRED_EVENT, onPasswordRequired)
  window.addEventListener(SESSION_EXPIRED_EVENT, onSessionExpired)
  if (!mustChangePassword.value) void refreshAll()
})

onBeforeUnmount(() => {
  window.removeEventListener(PASSWORD_REQUIRED_EVENT, onPasswordRequired)
  window.removeEventListener(SESSION_EXPIRED_EVENT, onSessionExpired)
  window.clearTimeout(taskTimer)
  window.clearTimeout(assetTimer)
  window.clearTimeout(downloadTimer)
})
</script>

<template>
  <div class="min-h-screen bg-neutral-50">
    <header class="sticky top-0 z-sticky bg-neutral-0/95 backdrop-blur border-b border-neutral-200">
      <div class="mx-auto flex h-topbar w-full max-w-[1400px] items-center gap-3 px-4 sm:px-8">
        <BrandMark variant="dark" :size="26" />
        <div class="min-w-0">
          <p class="text-[15px] font-bold leading-tight text-neutral-900">素材中心</p>
          <p class="text-micro leading-tight text-neutral-500">员工工作台</p>
        </div>
        <span v-if="isReview" class="badge badge-neutral shrink-0">审核账号</span>
        <div class="flex-1" />
        <span
          class="hidden h-8 w-8 shrink-0 items-center justify-center rounded-pill bg-brand-100 text-[13px] font-medium text-brand-600 sm:inline-flex"
        >
          {{ initial }}
        </span>
        <div class="hidden min-w-0 text-right sm:block">
          <p class="truncate text-caption font-medium text-neutral-900">{{ displayName }}</p>
          <p class="truncate text-micro text-neutral-500">{{ storeName }}</p>
        </div>
        <button type="button" class="btn btn-secondary btn-sm" @click="router.push('/staff/assistant')">
          <BaseIcon name="sparkles" :size="14" />
          <span class="hidden sm:inline">AI 助手</span>
        </button>
        <button
          v-if="isEmployee"
          type="button"
          class="btn btn-secondary btn-sm"
          @click="passwordOpen = true"
        >
          <BaseIcon name="lock" :size="14" />
          <span class="hidden sm:inline">修改密码</span>
        </button>
        <button type="button" class="btn btn-ghost btn-sm" :disabled="loggingOut" @click="handleLogout">
          <BaseIcon name="logout" :size="15" />
          <span class="hidden sm:inline">{{ loggingOut ? '退出中…' : '退出' }}</span>
        </button>
      </div>
    </header>

    <main class="mx-auto w-full max-w-[1400px] px-4 py-6 sm:px-8">
      <div
        v-if="isReview"
        class="mb-5 flex items-start gap-3 rounded-card border border-feedback-warning bg-feedback-warning-bg px-4 py-3"
      >
        <BaseIcon name="info" :size="18" class="mt-0.5 shrink-0 text-feedback-warning" />
        <div>
          <p class="text-caption font-medium text-feedback-warning">审核账号仅可查看，不能领取、预览或下载</p>
          <p class="mt-1 text-micro leading-[16px] text-neutral-600">
            当前账号没有任务和素材数据；如需查看内容，请使用员工账号登录。
          </p>
        </div>
      </div>

      <div class="mb-5 flex flex-col gap-4 sm:flex-row sm:items-end sm:justify-between">
        <div>
          <h1 class="text-h1 font-bold text-neutral-900">
            {{ activePage === 'tasks' ? '任务中心' : activePage === 'assets' ? '素材库' : '下载记录' }}
          </h1>
          <p class="mt-1 text-caption text-neutral-500">
            <template v-if="activePage === 'tasks'">领取活动任务，下载已上架的图片、视频与物料包。</template>
            <template v-else-if="activePage === 'assets'">浏览已上架的图片、视频与物料包。</template>
            <template v-else>查看你的下载记录，需要时重新下载。</template>
          </p>
        </div>
        <div class="grid w-full grid-cols-3 gap-1 rounded-control bg-neutral-100 p-1 sm:inline-grid sm:w-auto">
          <button
            v-for="page in staffPages"
            :key="page.key"
            type="button"
            class="inline-flex items-center justify-center gap-1.5 rounded-control px-4 py-2 text-caption font-medium transition-colors"
            :class="
              activePage === page.key
                ? 'bg-neutral-0 text-neutral-900 shadow-e1'
                : 'text-neutral-500 hover:text-neutral-700'
            "
            @click="goPage(page.path)"
          >
            <BaseIcon :name="page.icon" :size="14" />
            {{ page.label }}
          </button>
        </div>
      </div>

      <!-- 任务 -->
      <section v-if="activePage === 'tasks'" class="space-y-4">
        <div class="card p-4">
          <div class="flex flex-col gap-3 lg:flex-row lg:items-end lg:justify-between">
            <div class="w-full lg:max-w-sm">
              <label class="label" for="staff-task-search">搜索任务</label>
              <div class="relative">
                <BaseIcon name="search" :size="16" class="absolute left-3 top-1/2 -translate-y-1/2 text-neutral-400" />
                <input
                  id="staff-task-search"
                  v-model="taskKeyword"
                  class="input pl-9"
                  type="search"
                  placeholder="输入任务标题"
                />
              </div>
            </div>
            <div class="flex flex-wrap gap-2">
              <button
                v-for="option in taskStatusOptions"
                :key="option.value || 'active'"
                type="button"
                class="chip"
                :class="{ 'is-active': taskStatus === option.value }"
                @click="setTaskStatus(option.value)"
              >
                {{ option.label }}
              </button>
            </div>
          </div>
        </div>

        <div v-if="taskLoading" class="grid gap-4 md:grid-cols-2">
          <div v-for="index in 4" :key="index" class="card p-5 space-y-3">
            <div class="skeleton h-5 w-2/3" />
            <div class="skeleton h-3 w-full" />
            <div class="skeleton h-3 w-4/5" />
            <div class="skeleton h-9 w-full" />
          </div>
        </div>

        <div v-else-if="taskError" class="card">
          <EmptyState icon="alert" title="任务加载失败" :description="taskError">
            <template #action>
              <button type="button" class="btn btn-primary" @click="loadTasks">重试</button>
            </template>
          </EmptyState>
        </div>

        <div v-else-if="tasks.length === 0" class="card">
          <EmptyState
            icon="clipboard"
            :title="isReview ? '审核账号暂无任务' : '暂无符合条件的任务'"
            :description="
              isReview
                ? '审核账号只能查看空列表，领取与下载均不可用。'
                : taskKeyword || taskStatus
                  ? '换一个关键词或筛选条件试试。'
                  : '总部发布活动任务后会出现在这里。'
            "
          />
        </div>

        <template v-else>
          <div class="grid gap-4 md:grid-cols-2">
            <article
              v-for="task in tasks"
              :key="task.id"
              class="card flex cursor-pointer flex-col p-5 transition-shadow hover:shadow-e2"
              @click="openTask(task)"
            >
              <div class="flex items-start gap-3">
                <div
                  class="flex h-10 w-10 shrink-0 items-center justify-center rounded-control bg-brand-50 text-brand-600"
                >
                  <BaseIcon name="clipboard" :size="20" />
                </div>
                <div class="min-w-0 flex-1">
                  <h2 class="truncate text-h3 font-bold text-neutral-900" :title="task.title">
                    {{ task.title }}
                  </h2>
                  <p class="mt-2 line-clamp-2 whitespace-pre-line text-caption leading-[18px] text-neutral-600">
                    {{ task.content }}
                  </p>
                </div>
                <span :class="taskBadge(task).className" class="shrink-0">{{ taskBadge(task).label }}</span>
              </div>

              <div class="mt-4 flex flex-wrap items-center gap-x-4 gap-y-1 text-micro text-neutral-500">
                <span class="inline-flex items-center gap-1">
                  <BaseIcon name="calendar" :size="12" />
                  发布 {{ formatDateTime(task.publishedAt) }}
                </span>
                <span class="inline-flex items-center gap-1">
                  <BaseIcon name="clock" :size="12" />
                  {{ task.deadlineAt ? `截止 ${formatDateTime(task.deadlineAt)}` : '长期有效' }}
                </span>
                <span class="inline-flex items-center gap-1">
                  <BaseIcon name="users" :size="12" />
                  {{ task.claimCount }} 人已领取
                </span>
                <span v-if="task.claimed && task.claimedAt" class="inline-flex items-center gap-1 text-feedback-success">
                  <BaseIcon name="check" :size="12" />
                  领取于 {{ formatDateTime(task.claimedAt) }}
                </span>
              </div>

              <div class="mt-4 flex items-center gap-2 border-t border-neutral-100 pt-4">
                <button type="button" class="btn btn-secondary btn-sm" @click.stop="openTask(task)">
                  查看详情
                </button>
                <button
                  v-if="!task.claimed && !task.expired"
                  type="button"
                  class="btn btn-primary btn-sm"
                  :disabled="claimingId === task.id"
                  @click.stop="claimTask(task)"
                >
                  <BaseIcon name="check" :size="14" />
                  {{ claimingId === task.id ? '领取中…' : '领取任务' }}
                </button>
                <span v-else-if="task.claimed" class="inline-flex items-center gap-1 text-caption text-feedback-success">
                  <BaseIcon name="check" :size="14" />
                  已领取
                </span>
                <span v-else class="text-caption text-neutral-400">已截止</span>
              </div>
            </article>
          </div>

          <PaginationBar
            :page="taskPage"
            :page-size="TASK_PAGE_SIZE"
            :total="taskTotal"
            @update:page="onTaskPage"
          />
        </template>
      </section>

      <!-- 素材 -->
      <section v-else-if="activePage === 'assets'" class="space-y-4">
        <div class="card grid gap-3 p-4 sm:grid-cols-[1fr_170px_160px]">
          <div>
            <label class="label" for="staff-asset-search">搜索素材</label>
            <div class="relative">
              <BaseIcon name="search" :size="16" class="absolute left-3 top-1/2 -translate-y-1/2 text-neutral-400" />
              <input
                id="staff-asset-search"
                v-model="assetKeyword"
                class="input pl-9"
                type="search"
                placeholder="输入素材名称、文件名或编号"
              />
            </div>
          </div>
          <div>
            <label class="label" for="staff-asset-category">分类</label>
            <select
              id="staff-asset-category"
              v-model="assetCategory"
              class="select"
              @change="resetAssetPageAndLoad"
            >
              <option value="">全部分类</option>
              <option v-for="option in CATEGORY_OPTIONS" :key="option.value" :value="option.value">
                {{ option.label }}
              </option>
            </select>
          </div>
          <div>
            <label class="label" for="staff-asset-type">类型</label>
            <select id="staff-asset-type" v-model="assetType" class="select" @change="resetAssetPageAndLoad">
              <option value="">全部类型</option>
              <option value="IMAGE">图片</option>
              <option value="VIDEO">视频</option>
              <option value="ARCHIVE">压缩包</option>
            </select>
          </div>
        </div>

        <div v-if="assetLoading" class="grid grid-cols-2 gap-4 sm:grid-cols-3 xl:grid-cols-4">
          <div v-for="index in 8" :key="index" class="card overflow-hidden">
            <div class="skeleton aspect-[4/3] w-full rounded-none" />
            <div class="space-y-2 p-3">
              <div class="skeleton h-3 w-4/5" />
              <div class="skeleton h-3 w-1/2" />
            </div>
          </div>
        </div>

        <div v-else-if="assetError" class="card">
          <EmptyState icon="alert" title="素材加载失败" :description="assetError">
            <template #action>
              <button type="button" class="btn btn-primary" @click="loadAssets">重试</button>
            </template>
          </EmptyState>
        </div>

        <div v-else-if="assets.length === 0" class="card">
          <EmptyState
            icon="image"
            :title="isReview ? '审核账号暂无素材' : '暂无已上架素材'"
            :description="
              isReview
                ? '审核账号只能查看空列表，预览与下载均不可用。'
                : assetKeyword || assetCategory || assetType
                  ? '换一个关键词或筛选条件试试。'
                  : '管理员上架素材后会出现在这里。'
            "
          />
        </div>

        <template v-else>
          <div class="grid grid-cols-2 gap-4 sm:grid-cols-3 xl:grid-cols-4">
            <article
              v-for="asset in assets"
              :key="asset.assetId"
              class="card group cursor-pointer overflow-hidden transition-shadow hover:shadow-e2"
              @click="openAsset(asset)"
            >
              <div
                class="relative flex aspect-[4/3] items-center justify-center overflow-hidden"
                :class="asset.assetType === 'IMAGE' ? 'bg-thumb-rose' : 'bg-thumb-gold'"
              >
                <img
                  v-if="thumbs[asset.assetId]"
                  :src="thumbs[asset.assetId]"
                  :alt="asset.name"
                  class="absolute inset-0 h-full w-full object-contain bg-white"
                  loading="lazy"
                />
                <BaseIcon
                  v-else
                  :name="asset.assetType === 'IMAGE' ? 'image' : asset.assetType === 'VIDEO' ? 'video' : 'folder'"
                  :size="34"
                  class="text-white/85"
                  :stroke-width="1.2"
                />
                <span class="absolute left-2 top-2 badge badge-neutral bg-neutral-0/90">
                  {{ assetTypeLabel(asset.assetType) }}
                </span>
                <span
                  v-if="asset.assetType === 'VIDEO'"
                  class="absolute bottom-2 left-2 inline-flex items-center gap-1 rounded-pill bg-neutral-900/60 px-1.5 py-0.5 text-[10px] leading-[12px] text-white"
                >
                  <BaseIcon name="video" :size="10" />
                  视频
                </span>
              </div>
              <div class="p-3">
                <p class="truncate text-caption font-medium text-neutral-900" :title="asset.name">
                  {{ asset.name }}
                </p>
                <p class="mt-1 text-micro text-neutral-500">
                  {{ categoryLabel(asset.categoryCode) }} · {{ formatBytes(asset.fileSize) }}
                </p>
              </div>
            </article>
          </div>

          <PaginationBar
            :page="assetPage"
            :page-size="ASSET_PAGE_SIZE"
            :total="assetTotal"
            @update:page="onAssetPage"
          />
        </template>
      </section>

      <!-- 下载记录 -->
      <section v-else class="space-y-4">
        <div class="card flex flex-col gap-3 p-4 lg:flex-row lg:items-end lg:justify-between">
          <div class="w-full lg:max-w-sm">
            <label class="label" for="staff-download-search">搜索下载记录</label>
            <div class="relative">
              <BaseIcon name="search" :size="16" class="absolute left-3 top-1/2 -translate-y-1/2 text-neutral-400" />
              <input
                id="staff-download-search"
                v-model="downloadKeyword"
                class="input pl-9"
                type="search"
                placeholder="输入素材名称或文件名"
              />
            </div>
          </div>
          <p class="text-micro text-neutral-400">下载记录来自服务端，按下载时间倒序</p>
        </div>

        <div v-if="downloadLoading" class="space-y-2">
          <div v-for="index in 3" :key="index" class="card flex items-center gap-3 p-4">
            <div class="skeleton h-10 w-10 rounded-control" />
            <div class="flex-1 space-y-2">
              <div class="skeleton h-4 w-1/3" />
              <div class="skeleton h-3 w-2/3" />
            </div>
          </div>
        </div>

        <div v-else-if="downloadError" class="card">
          <EmptyState icon="alert" title="下载记录加载失败" :description="downloadError">
            <template #action>
              <button type="button" class="btn btn-primary" @click="loadDownloads">重试</button>
            </template>
          </EmptyState>
        </div>

        <div v-else-if="downloads.length === 0" class="card">
          <EmptyState
            icon="download"
            :title="downloadKeyword ? '没有匹配的下载记录' : '暂无下载记录'"
            :description="
              downloadKeyword
                ? '换一个关键词试试。'
                : '从任务或素材库下载文件后，记录会出现在这里。'
            "
          />
        </div>

        <template v-else>
          <div class="space-y-2">
            <article
              v-for="record in downloads"
              :key="record.id"
              class="card flex flex-col gap-3 p-4 sm:flex-row sm:items-center"
            >
              <div
                class="flex h-10 w-10 shrink-0 items-center justify-center rounded-control bg-neutral-100 text-neutral-500"
              >
                <BaseIcon :name="downloadIcon(record)" :size="20" />
              </div>
              <div class="min-w-0 flex-1">
                <div class="flex flex-wrap items-center gap-2">
                  <p class="truncate text-caption font-medium text-neutral-900" :title="record.assetName">
                    {{ record.assetName }}
                  </p>
                  <span class="badge badge-neutral">{{ downloadSourceLabel(record) }}</span>
                </div>
                <p class="mt-1 truncate text-micro text-neutral-500" :title="record.filename">
                  {{ record.filename }}
                </p>
                <p class="mt-1 text-micro text-neutral-400">
                  {{ downloadSize(record) }} · {{ formatDateTime(record.downloadedAt) }}
                </p>
              </div>
              <button
                type="button"
                class="btn btn-secondary btn-sm shrink-0"
                :disabled="downloadingHistoryId === record.assetId"
                @click="redownload(record)"
              >
                <BaseIcon name="download" :size="14" />
                {{ downloadingHistoryId === record.assetId ? '准备下载…' : '重新下载' }}
              </button>
            </article>
          </div>

          <PaginationBar
            :page="downloadPage"
            :page-size="DOWNLOAD_PAGE_SIZE"
            :total="downloadTotal"
            @update:page="onDownloadPage"
          />
        </template>
      </section>
    </main>

    <!-- 任务详情 -->
    <BaseModal
      :open="taskDetailOpen"
      :title="activeTask?.title || '任务详情'"
      :width="860"
      @close="closeTaskDetail"
    >
      <div v-if="taskDetailLoading" class="space-y-3">
        <div class="skeleton h-5 w-2/3" />
        <div class="skeleton h-3 w-full" />
        <div class="skeleton h-3 w-5/6" />
        <div class="skeleton h-24 w-full" />
      </div>

      <div v-else-if="taskDetailError">
        <EmptyState icon="alert" title="任务详情加载失败" :description="taskDetailError">
          <template #action>
            <button type="button" class="btn btn-primary" @click="loadTaskDetail">重试</button>
          </template>
        </EmptyState>
      </div>

      <div v-else-if="activeTask" class="max-h-[70vh] space-y-5 overflow-y-auto pr-1">
        <div class="flex flex-wrap items-center gap-2">
          <span :class="taskBadge(activeTask).className">{{ taskBadge(activeTask).label }}</span>
          <span class="text-micro text-neutral-500">发布于 {{ formatDateTime(activeTask.publishedAt) }}</span>
          <span class="text-micro text-neutral-500">
            {{ activeTask.deadlineAt ? `截止 ${formatDateTime(activeTask.deadlineAt)}` : '长期有效' }}
          </span>
          <span class="text-micro text-neutral-500">{{ activeTask.claimCount }} 人已领取</span>
        </div>

        <p class="whitespace-pre-line text-body leading-[26px] text-neutral-700">
          {{ activeTask.content }}
        </p>

        <div class="rounded-card border border-neutral-100 bg-neutral-25 p-4">
          <div class="flex flex-wrap items-center justify-between gap-3">
            <div class="min-w-0">
              <p class="section-title">活动素材包</p>
              <p class="mt-1 truncate text-caption text-neutral-500">
                {{ activeTask.activityAsset.name }} · {{ formatBytes(activeTask.activityAsset.fileSize) }}
              </p>
            </div>
            <button
              v-if="isEmployee"
              type="button"
              class="btn btn-primary btn-sm"
              :disabled="!canDownloadPackage || downloadingAssetId === activeTask.activityAsset.assetId"
              @click="downloadTaskPackage"
            >
              <BaseIcon name="download" :size="14" />
              {{ downloadingAssetId === activeTask.activityAsset.assetId ? '准备下载…' : '下载活动包' }}
            </button>
          </div>

          <p
            v-if="isEmployee && !activeTask.claimed && !activeTask.expired"
            class="help-text"
          >
            领取任务后可下载活动包及包内素材；截止后仍可下载。
          </p>
          <p v-else-if="isEmployee && !activeTask.activityAsset.available" class="help-text">
            活动包已下架，暂时无法下载。
          </p>

          <PackageContents
            v-if="isEmployee && canDownloadPackage && activeTask.activityAsset.children?.length"
            :asset="activeTask.activityAsset"
            compact
            class="mt-3"
          />
          <p
            v-else-if="isEmployee && !canDownloadPackage"
            class="mt-3 rounded-control border border-dashed border-neutral-200 px-3 py-4 text-center text-micro text-neutral-400"
          >
            领取任务后展示包内图片和视频。
          </p>
        </div>

        <p v-if="isReview" class="text-caption text-neutral-500">
          审核账号不能领取或下载任务素材。
        </p>
      </div>

      <template #footer>
        <button type="button" class="btn btn-secondary btn-sm" @click="closeTaskDetail">关闭</button>
        <button
          v-if="isEmployee && activeTask && !activeTask.claimed && !activeTask.expired"
          type="button"
          class="btn btn-primary btn-sm"
          :disabled="claimingId === activeTask.id"
          @click="claimTask(activeTask)"
        >
          <BaseIcon name="check" :size="14" />
          {{ claimingId === activeTask.id ? '领取中…' : '领取任务' }}
        </button>
      </template>
    </BaseModal>

    <!-- 素材详情 -->
    <BaseModal
      :open="assetDetailOpen"
      :title="assetDetail?.name || '素材详情'"
      :width="920"
      @close="closeAssetDetail"
    >
      <div v-if="assetDetailLoading" class="space-y-3">
        <div class="skeleton aspect-[16/9] w-full" />
        <div class="skeleton h-4 w-2/3" />
        <div class="skeleton h-3 w-1/2" />
      </div>

      <div v-else-if="assetDetailError">
        <EmptyState icon="alert" title="素材详情加载失败" :description="assetDetailError" />
      </div>

      <div v-else-if="assetDetail" class="max-h-[70vh] space-y-4 overflow-y-auto pr-1">
        <section
          v-if="assetDetail.assetType === 'ARCHIVE'"
          class="rounded-card border border-neutral-100 p-4"
        >
          <PackageContents :asset="assetDetail" />
        </section>

        <section v-else class="overflow-hidden rounded-card bg-neutral-900">
          <img
            v-if="previewSrc && !previewIsVideo"
            :src="previewSrc"
            :alt="assetDetail.name"
            class="mx-auto block max-h-[52vh] w-auto max-w-full object-contain bg-white"
            @click="fullPreviewOpen = true"
          />
          <video
            v-else-if="previewSrc && previewIsVideo"
            :src="previewSrc"
            class="mx-auto block max-h-[52vh] w-full bg-black"
            controls
            playsinline
            preload="metadata"
          />
          <div v-else class="flex aspect-[16/9] flex-col items-center justify-center gap-2 text-white/70">
            <BaseIcon
              :name="assetDetail.assetType === 'IMAGE' ? 'image' : 'video'"
              :size="40"
              :stroke-width="1.2"
            />
            <span class="text-caption">
              {{ assetPreviewLoading ? '正在加载预览…' : assetPreviewError || '暂不支持在线预览' }}
            </span>
          </div>
        </section>

        <div class="grid gap-3 text-caption sm:grid-cols-2">
          <div class="flex items-center justify-between gap-3 border-b border-neutral-100 py-2">
            <span class="text-neutral-500">文件类型</span>
            <span class="text-neutral-900">{{ assetTypeLabel(assetDetail.assetType) }}</span>
          </div>
          <div class="flex items-center justify-between gap-3 border-b border-neutral-100 py-2">
            <span class="text-neutral-500">所属分类</span>
            <span class="text-neutral-900">{{ categoryLabel(assetDetail.categoryCode) }}</span>
          </div>
          <div class="flex items-center justify-between gap-3 border-b border-neutral-100 py-2">
            <span class="text-neutral-500">文件大小</span>
            <span class="text-neutral-900">{{ formatBytes(assetDetail.fileSize) }}</span>
          </div>
          <div class="flex items-center justify-between gap-3 border-b border-neutral-100 py-2">
            <span class="text-neutral-500">上架时间</span>
            <span class="text-neutral-900">
              {{ assetDetail.publishedAt ? formatDateTime(assetDetail.publishedAt) : '—' }}
            </span>
          </div>
        </div>

        <p class="truncate text-micro text-neutral-400" :title="assetDetail.originalFilename">
          {{ assetDetail.originalFilename }}
        </p>
        <p v-if="assetDetail.taskId" class="help-text">
          该素材关联任务，请先在「任务」中领取对应任务后再下载。
        </p>
      </div>

      <template #footer>
        <button type="button" class="btn btn-secondary btn-sm" @click="closeAssetDetail">关闭</button>
        <button
          v-if="isEmployee && assetDetail"
          type="button"
          class="btn btn-primary btn-sm"
          :disabled="downloadingAssetId === assetDetail.assetId"
          @click="downloadAsset"
        >
          <BaseIcon name="download" :size="14" />
          {{ downloadingAssetId === assetDetail.assetId ? '准备下载…' : '下载素材' }}
        </button>
      </template>
    </BaseModal>

    <AssetPreviewModal
      v-if="assetDetail"
      :open="fullPreviewOpen"
      :asset-id="assetDetail.assetId"
      :title="assetDetail.name"
      :preview="assetPreview"
      mode="employee"
      @close="fullPreviewOpen = false"
    />

    <ChangePasswordModal
      :open="passwordOpen"
      @close="passwordOpen = false"
      @success="passwordOpen = false"
    />
    <ChangePasswordModal :open="mustChangePassword" forced @success="onPasswordChanged" />
  </div>
</template>
