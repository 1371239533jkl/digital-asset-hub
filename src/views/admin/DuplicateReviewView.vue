<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import { intelligenceApi } from '../../api'
import type { DuplicateGroup } from '../../api/types'
import { useToast } from '../../composables/useToast'
import PageHeader from '../../components/ui/PageHeader.vue'
import BaseIcon from '../../components/ui/BaseIcon.vue'
import EmptyState from '../../components/ui/EmptyState.vue'

const router = useRouter()
const { error: toastError } = useToast()
const groups = ref<DuplicateGroup[]>([])
const threshold = ref(8)
const loading = ref(false)
const errorMessage = ref('')

async function load() {
  loading.value = true
  errorMessage.value = ''
  try {
    const result = await intelligenceApi.duplicateGroups(threshold.value)
    groups.value = result.items
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '检测结果加载失败'
  } finally {
    loading.value = false
  }
}

async function openDetail(id: string) {
  try {
    const result = await intelligenceApi.asset(id, true)
    const hits = result.complianceHits.map((item) => item.term).join('、')
    toastError(hits ? `合规风险 ${result.complianceScore} 分，命中：${hits}` : '该素材未命中当前违禁词表')
  } catch (error) {
    toastError(error instanceof Error ? error.message : '素材检测详情加载失败')
  }
}

onMounted(load)
</script>

<template>
  <div class="space-y-5">
    <PageHeader title="重复素材审核" description="基于图片感知哈希发现完全重复或视觉相近素材，审核员查看后在素材详情中处理。" />
    <div class="card flex flex-wrap items-end gap-3 p-4">
      <label class="w-48">
        <span class="label">相似阈值（汉明距离）</span>
        <input v-model.number="threshold" class="input" type="number" min="0" max="16" />
      </label>
      <button class="btn btn-primary" :disabled="loading" @click="load">
        <BaseIcon name="refresh" :size="15" /> {{ loading ? '检测中…' : '重新检测' }}
      </button>
      <p class="text-micro text-neutral-500">阈值越小，匹配越严格。系统提供合并建议，不会自动删除文件。</p>
    </div>
    <div v-if="errorMessage" class="card p-4 text-feedback-danger">{{ errorMessage }}</div>
    <div v-else-if="loading" class="card p-8 text-center text-neutral-500">正在计算图片指纹…</div>
    <EmptyState v-else-if="groups.length === 0" icon="check" title="没有发现相似图片" description="新上传的图片会在此参与检测。" />
    <article v-for="group in groups" :key="group.asset.assetId" class="card p-5">
      <div class="mb-4 flex items-center justify-between">
        <div>
          <p class="text-caption font-semibold text-neutral-900">候选重复组</p>
          <p class="mt-1 text-micro text-neutral-500">相似匹配由感知哈希产生，请人工确认后处理</p>
        </div>
        <span class="badge badge-warning">待审核 · {{ group.matches.length + 1 }} 项</span>
      </div>
      <div class="grid gap-3 md:grid-cols-2">
        <div class="rounded-card border border-neutral-200 p-4">
          <p class="text-micro text-neutral-500">基准素材</p>
          <p class="mt-1 font-medium">{{ group.asset.name }}</p>
          <p class="text-micro text-neutral-500">{{ group.asset.assetId }} · {{ group.asset.originalFilename }}</p>
          <div class="mt-3 flex gap-2">
            <button class="btn btn-secondary btn-sm" @click="router.push(`/portal/assets/${group.asset.assetId}`)">查看详情</button>
            <button class="btn btn-ghost btn-sm" @click="openDetail(group.asset.assetId)">合规检查</button>
          </div>
        </div>
        <div v-for="match in group.matches" :key="match.asset.assetId" class="rounded-card border border-feedback-warning p-4">
          <p class="text-micro text-feedback-warning">相似候选 · 汉明距离 {{ match.distance }}</p>
          <p class="mt-1 font-medium">{{ match.asset.name }}</p>
          <p class="text-micro text-neutral-500">{{ match.asset.assetId }} · {{ match.asset.originalFilename }}</p>
          <div class="mt-3 flex gap-2">
            <button class="btn btn-secondary btn-sm" @click="router.push(`/portal/assets/${match.asset.assetId}`)">查看详情</button>
            <button class="btn btn-ghost btn-sm" @click="openDetail(match.asset.assetId)">合规检查</button>
          </div>
        </div>
      </div>
    </article>
  </div>
</template>
