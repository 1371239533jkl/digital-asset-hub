<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import { intelligenceApi } from '../../api'
import { useToast } from '../../composables/useToast'
import PageHeader from '../../components/ui/PageHeader.vue'
import BaseIcon from '../../components/ui/BaseIcon.vue'
import EmptyState from '../../components/ui/EmptyState.vue'

interface Member {
  assetId: string
  name: string
  assetType: string
  status: string
  fileSize: number
  phashDistance: number
  dhashDistance: number
  isKeep: boolean
}

interface DupGroup {
  groupId: number
  kind: string
  status: string
  keepAssetId: string | null
  memberCount: number
  members: Member[]
}

const router = useRouter()
const { error: toastError } = useToast()
const groups = ref<DupGroup[]>([])
const loading = ref(false)
const errorMessage = ref('')
const page = ref(1)
const total = ref(0)
const PAGE_SIZE = 20

async function load() {
  loading.value = true
  errorMessage.value = ''
  try {
    const result = await intelligenceApi.duplicateGroups({ page: page.value, pageSize: PAGE_SIZE })
    groups.value = result.items as unknown as DupGroup[]
    total.value = result.total
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '重复组加载失败'
  } finally {
    loading.value = false
  }
}

async function checkCompliance(assetId: string) {
  try {
    const result = await intelligenceApi.complianceResult(assetId) as {
      score: number; level: string; hits: { term: string; severity: number }[]
    }
    if (result?.hits?.length) {
      const terms = result.hits.map((h: { term: string }) => h.term).join('、')
      toastError(`合规风险 ${result.score} 分（${result.level}），命中：${terms}`)
    } else {
      toastError('该素材未命中当前违禁词表')
    }
  } catch {
    toastError('合规检测结果加载失败')
  }
}

onMounted(load)
</script>

<template>
  <div class="space-y-5">
    <PageHeader title="重复素材审核" description="基于图片感知哈希发现完全重复或视觉相近素材，审核员查看后在素材详情中处理。" />
    <div class="card flex flex-wrap items-end gap-3 p-4">
      <button class="btn btn-primary" :disabled="loading" @click="load">
        <BaseIcon name="refresh" :size="15" /> {{ loading ? '加载中…' : '刷新' }}
      </button>
      <p v-if="total > 0" class="text-micro text-neutral-500">共 {{ total }} 个待处理重复组</p>
    </div>
    <div v-if="errorMessage" class="card p-4 text-feedback-danger">{{ errorMessage }}</div>
    <div v-else-if="loading" class="card p-8 text-center text-neutral-500">正在加载重复组…</div>
    <EmptyState v-else-if="groups.length === 0" icon="check" title="没有发现待处理的重复组" description="新上传的图片会参与感知哈希检测。" />
    <article v-for="group in groups" :key="group.groupId" class="card p-5">
      <div class="mb-4 flex items-center justify-between">
        <div>
          <p class="text-caption font-semibold text-neutral-900">
            {{ group.kind === 'EXACT' ? '完全重复' : '相似图片' }} · 组 #{{ group.groupId }}
          </p>
          <p class="mt-1 text-micro text-neutral-500">共 {{ group.memberCount }} 项，请人工确认后在素材详情中处理</p>
        </div>
        <span class="badge badge-warning">待审核</span>
      </div>
      <div class="grid gap-3 md:grid-cols-2">
        <div
          v-for="member in group.members"
          :key="member.assetId"
          class="rounded-card border p-4"
          :class="member.isKeep ? 'border-brand-500' : 'border-neutral-200'"
        >
          <p class="text-micro" :class="member.isKeep ? 'text-brand-600 font-medium' : 'text-neutral-500'">
            {{ member.isKeep ? '保留项' : `相似候选 · pHash ${member.phashDistance} / dHash ${member.dhashDistance}` }}
          </p>
          <p class="mt-1 font-medium text-neutral-900">{{ member.name }}</p>
          <p class="text-micro text-neutral-500">{{ member.assetId }} · {{ member.assetType }}</p>
          <div class="mt-3 flex gap-2">
            <button class="btn btn-secondary btn-sm" @click="router.push(`/portal/assets/${member.assetId}`)">查看详情</button>
            <button class="btn btn-ghost btn-sm" @click="checkCompliance(member.assetId)">合规检查</button>
          </div>
        </div>
      </div>
    </article>
  </div>
</template>
