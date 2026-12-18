<script setup lang="ts">
import { ref } from 'vue'
import { useRouter } from 'vue-router'
import { intelligenceApi } from '../../api'
import { ApiError } from '../../api/client'
import { useSession } from '../../stores/session'
import BaseIcon from '../../components/ui/BaseIcon.vue'
import BrandMark from '../../components/ui/BrandMark.vue'
import EmptyState from '../../components/ui/EmptyState.vue'
import { categoryLabel, formatBytes } from '../../utils/format'

const router = useRouter()
const { state } = useSession()
const query = ref('')
const loading = ref(false)
const error = ref('')

interface SearchItem {
  assetId: string
  name: string
  categoryCode: string
  fileSize: number
  originalFilename?: string
  assetType: string
}
const searchItems = ref<SearchItem[]>([])
const searchTotal = ref(0)
const searchFallback = ref(false)

const copyTarget = ref('')
const copyResult = ref<{ copy: string; fallback: boolean; complianceLevel: string } | null>(null)
const copyLoading = ref(false)

async function search() {
  if (!query.value.trim() || loading.value) return
  loading.value = true
  error.value = ''
  searchItems.value = []
  try {
    const r = await intelligenceApi.search(query.value.trim()) as unknown as {
      items: SearchItem[]; total: number; fallback: boolean
    }
    searchItems.value = r.items ?? []
    searchTotal.value = r.total ?? 0
    searchFallback.value = r.fallback ?? false
  } catch (caught) {
    error.value = caught instanceof ApiError ? caught.message : '检索服务暂不可用'
  } finally {
    loading.value = false
  }
}

async function generateCopy(assetId: string) {
  copyLoading.value = true
  copyTarget.value = assetId
  copyResult.value = null
  try {
    const r = await intelligenceApi.copy(assetId, { tone: 'casual', length: 100 }) as unknown as {
      copy: string; fallback: boolean; complianceLevel: string
    }
    copyResult.value = r
  } catch (caught) {
    error.value = caught instanceof Error ? caught.message : '文案生成失败'
  } finally {
    copyLoading.value = false
  }
}

async function copyText(text: string) {
  await navigator.clipboard.writeText(text)
}
</script>

<template>
  <div class="min-h-screen bg-neutral-50">
    <header class="border-b border-neutral-200 bg-white">
      <div class="mx-auto flex h-topbar max-w-[1100px] items-center gap-3 px-4 sm:px-8">
        <BrandMark variant="dark" :size="26" />
        <div><p class="font-bold text-neutral-900">素材 AI 助手</p><p class="text-micro text-neutral-500">{{ state.user?.displayName || '门店员工' }}</p></div>
        <div class="flex-1" />
        <button class="btn btn-secondary btn-sm" @click="router.push('/staff/assets')">返回素材库</button>
      </div>
    </header>
    <main class="mx-auto max-w-[1100px] space-y-5 px-4 py-8 sm:px-8">
      <section class="rounded-card bg-brand-700 p-6 text-white sm:p-8">
        <p class="text-h2 font-bold">描述你想找的素材</p>
        <p class="mt-2 text-caption text-white/75">例如：夏天、户外、饮料；搜索会匹配已上架素材名称、文件名与已提取正文。</p>
        <form class="mt-5 flex flex-col gap-2 sm:flex-row" @submit.prevent="search">
          <input v-model="query" class="input flex-1" placeholder="输入场景、商品或活动关键词" maxlength="500" />
          <button class="btn bg-white text-brand-700 hover:bg-neutral-100" :disabled="loading">
            <BaseIcon name="search" :size="16" /> {{ loading ? '搜索中…' : '找素材' }}
          </button>
        </form>
      </section>
      <p v-if="error" class="rounded-control bg-feedback-danger-bg p-3 text-caption text-feedback-danger">{{ error }}</p>
      <p v-if="searchTotal > 0" class="text-caption text-neutral-600">
        找到 {{ searchTotal }} 项{{ searchFallback ? ' · 本地规则检索' : ' · AI 解析' }}
      </p>
      <EmptyState v-if="searchItems.length === 0 && !loading && searchTotal === 0 && searchItems !== null && query" icon="search" title="没有找到匹配素材" description="试试更短的关键词，或使用商品分类名称。" />
      <section v-if="searchItems.length" class="grid gap-4 md:grid-cols-2">
        <article v-for="asset in searchItems" :key="asset.assetId" class="card space-y-3 p-4">
          <div><p class="font-semibold text-neutral-900">{{ asset.name }}</p><p class="mt-1 text-micro text-neutral-500">{{ categoryLabel(asset.categoryCode) }} · {{ formatBytes(asset.fileSize) }} · {{ asset.originalFilename }}</p></div>
          <div class="flex flex-wrap gap-2">
            <button class="btn btn-primary btn-sm" :disabled="copyLoading && copyTarget === asset.assetId" @click="generateCopy(asset.assetId)">
              <BaseIcon name="sparkles" :size="14" /> {{ copyLoading && copyTarget === asset.assetId ? '生成中…' : '生成宣传文案' }}
            </button>
            <button class="btn btn-secondary btn-sm" @click="router.push('/staff/assets')">去素材库预览</button>
          </div>
          <div v-if="copyResult && copyTarget === asset.assetId" class="rounded-control bg-neutral-50 p-3">
            <p class="whitespace-pre-wrap text-caption leading-6 text-neutral-800">{{ copyResult.copy }}</p>
            <p v-if="copyResult.complianceLevel !== 'LOW'" class="mt-2 text-micro text-feedback-warning">
              合规等级：{{ copyResult.complianceLevel }}，请确认无误后使用
            </p>
            <p v-if="copyResult.fallback" class="mt-1 text-micro text-neutral-400">当前为模板文案模式</p>
            <button class="btn btn-ghost btn-sm mt-2" @click="copyText(copyResult.copy)"><BaseIcon name="copy" :size="14" />复制文案</button>
          </div>
        </article>
      </section>
      <p class="text-micro text-neutral-400">AI 助手不会在出网请求中携带素材文件或个人信息。</p>
    </main>
  </div>
</template>
