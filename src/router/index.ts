import { createRouter, createWebHistory } from 'vue-router'
import { useSession } from '../stores/session'

const router = createRouter({
  history: createWebHistory(),
  routes: [
    {
      path: '/login',
      name: 'login',
      component: () => import('../views/LoginView.vue'),
      meta: { public: true, title: '登录' },
    },
    {
      path: '/',
      component: () => import('../components/layout/AppShell.vue'),
      children: [
        {
          path: '',
          redirect: () => {
            const { state, isAdmin, isStaff } = useSession()
            if (!state.user) return '/login'
            if (isAdmin.value) return '/portal'
            return isStaff.value ? '/staff' : '/login'
          },
        },
        {
          path: 'portal',
          name: 'admin-dashboard',
          component: () => import('../views/admin/DashboardView.vue'),
          meta: { title: '数据总览', role: 'ADMIN', wide: true },
        },
        {
          path: 'portal/assets',
          name: 'admin-assets',
          component: () => import('../views/admin/AdminAssetsView.vue'),
          meta: { title: '素材管理', role: 'ADMIN', wide: true },
        },
        {
          path: 'portal/assets/:id',
          name: 'admin-asset-detail',
          component: () => import('../views/admin/AdminAssetDetailView.vue'),
          meta: { title: '素材详情', role: 'ADMIN', wide: true },
        },
        {
          path: 'portal/duplicates',
          name: 'admin-duplicates',
          component: () => import('../views/admin/DuplicateReviewView.vue'),
          meta: { title: '重复素材审核', role: 'ADMIN', wide: true },
        },
        {
          path: 'portal/upload',
          name: 'admin-upload',
          component: () => import('../views/admin/UploadView.vue'),
          meta: { title: '素材入库', role: 'ADMIN', wide: true },
        },
        {
          path: 'portal/tasks',
          name: 'admin-tasks',
          component: () => import('../views/admin/AdminTasksView.vue'),
          meta: { title: '任务管理', role: 'ADMIN', wide: true },
        },
        {
          path: 'portal/tasks/:id',
          name: 'admin-task-detail',
          component: () => import('../views/admin/AdminTaskDetailView.vue'),
          meta: { title: '任务详情', role: 'ADMIN', wide: true },
        },
        {
          path: 'portal/download-logs',
          name: 'admin-download-logs',
          component: () => import('../views/admin/DownloadLogsView.vue'),
          meta: { title: '下载记录', role: 'ADMIN', wide: true },
        },
        {
          path: 'portal/operation-logs',
          name: 'admin-operation-logs',
          component: () => import('../views/admin/OperationLogsView.vue'),
          meta: { title: '操作日志', role: 'ADMIN', wide: true },
        },
        {
          // 员工账号已并入账号管理页，旧链接直接跳过去
          path: 'portal/employees',
          redirect: '/portal/accounts',
        },
        {
          path: 'portal/accounts',
          name: 'admin-accounts',
          component: () => import('../views/admin/AdminAccountsView.vue'),
          meta: { title: '账号管理', role: 'ADMIN', wide: true },
        },
      ],
    },
    {
      // 员工/审核账号登录后的素材中心（独立布局，不带管理端侧栏）
      path: '/staff',
      redirect: '/staff/tasks',
    },
    {
      path: '/staff/tasks',
      name: 'staff-tasks',
      component: () => import('../views/employee/StaffHomeView.vue'),
      meta: { title: '任务', role: 'STAFF' },
    },
    {
      path: '/staff/assets',
      name: 'staff-assets',
      component: () => import('../views/employee/StaffHomeView.vue'),
      meta: { title: '素材', role: 'STAFF' },
    },
    {
      path: '/staff/downloads',
      name: 'staff-downloads',
      component: () => import('../views/employee/StaffHomeView.vue'),
      meta: { title: '下载', role: 'STAFF' },
    },
    {
      path: '/staff/assistant',
      name: 'staff-assistant',
      component: () => import('../views/employee/StaffAssistantView.vue'),
      meta: { title: 'AI 助手', role: 'STAFF' },
    },
    {
      // 员工视角（管理端只读预览）：独立布局，不带管理端侧栏
      path: '/assets/:id',
      name: 'employee-asset-detail',
      component: () => import('../views/employee/AssetDetailView.vue'),
      meta: { title: '员工视角', role: 'ADMIN' },
    },
    {
      path: '/:pathMatch(.*)*',
      name: 'not-found',
      component: () => import('../views/NotFoundView.vue'),
      meta: { public: true, title: '页面不存在' },
    },
  ],
  scrollBehavior: () => ({ top: 0 }),
})

router.beforeEach((to) => {
  const { state, isAdmin, isStaff, isSuperAdmin } = useSession()

  if (to.meta.public) {
    // 已登录用户不用再看登录页；404 等页面仍按 public 正常展示
    if (to.name === 'login' && state.user) {
      return isAdmin.value ? '/portal' : '/staff'
    }
    return true
  }

  if (!state.user) {
    return { path: '/login', query: { redirect: to.fullPath } }
  }

  // 管理端只给 ADMIN，员工/审核账号只能进 /staff
  if (to.meta.role === 'ADMIN' && !isAdmin.value) return '/staff'
  if (to.meta.role === 'STAFF' && !isStaff.value) return '/portal'

  // 管理子账号只有唯一超级管理员能查看
  if (to.meta.superAdmin && !isSuperAdmin.value) {
    return '/portal'
  }

  return true
})

router.afterEach((to) => {
  const title = (to.meta.title as string | undefined) || '素材中心'
  document.title = `${title} · 素材中心`
})

export default router
