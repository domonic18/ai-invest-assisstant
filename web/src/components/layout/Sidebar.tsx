import {
  AlertOutlined,
  AppstoreOutlined,
  BarChartOutlined,
  BlockOutlined,
  BookOutlined,
  CalendarOutlined,
  CloudServerOutlined,
  DatabaseOutlined,
  DashboardOutlined,
  FileTextOutlined,
  FileDoneOutlined,
  FilterOutlined,
  FundOutlined,
  GlobalOutlined,
  HeatMapOutlined,
  MenuFoldOutlined,
  ExperimentOutlined,
  MessageOutlined,
  MoneyCollectOutlined,
  MenuUnfoldOutlined,
  PieChartOutlined,
  PlayCircleOutlined,
  ReadOutlined,
  RobotOutlined,
  SafetyCertificateOutlined,
  SettingOutlined,
  ShopOutlined,
  StarOutlined,
  TeamOutlined,
  ThunderboltOutlined,
  WeiboOutlined,
} from '@ant-design/icons'
import type { MenuProps } from 'antd'
import { Badge, Menu } from 'antd'
import { useEffect, useState, type MouseEvent as ReactMouseEvent, type ReactNode } from 'react'
import { useLocation, useNavigate } from 'react-router-dom'

import { canAccessFeature, type FeatureKey, type User } from '@ai-invest/shared'

import { useCollectorHealthBadgeCount } from '@/hooks/useCollectorHealth'
import { usePendingCount } from '@/hooks/useAdminAccount'
import { useAuthStore } from '@/stores/auth'
import { Brand } from '@/components/common/Brand'
import { SidebarReviewStatus } from '@/components/layout/SidebarReviewStatus'
import {
  SIDEBAR_COLLAPSED_WIDTH,
  SIDEBAR_DEFAULT_WIDTH,
  useSidebarStore,
} from '@/stores/sidebar'

type MenuItem = Required<MenuProps>['items'][number]

// 路由 → 功能模块：无权限用户隐藏对应菜单项（后端路由门控为执行层）
const FEATURE_BY_PATH: Record<string, FeatureKey> = {
  '/capital-flow': 'fund-flow',
  '/auction-review': 'auction',
  '/anomaly': 'anomaly',
  '/news': 'news',
  '/chain': 'chain',
  '/paper-trade': 'paper-trade',
  '/skills': 'skills',
  '/kb': 'kb',
  '/screening': 'screening',
}

function filterByFeature(items: MenuItem[], user: User | null): MenuItem[] {
  return items
    .map((item) => {
      if (
        item &&
        'children' in item &&
        Array.isArray(item.children) &&
        (item as { type?: string }).type === 'group'
      ) {
        return {
          ...item,
          children: filterByFeature(item.children as MenuItem[], user),
        } as MenuItem
      }
      return item
    })
    .filter((item) => {
      if (!item || !('key' in item)) return true
      const feature = FEATURE_BY_PATH[String(item.key)]
      return !feature || canAccessFeature(user, feature)
    })
}

// 导航信息架构：检测 → 分析 → 设置；桌面端知识库/技能广场/AI选股/投资日历入口在
// 右上角 Header（移动端 Header 收敛后由导航抽屉的「工具」分组承接）。
// 个人设置走右上角头像下拉（侧边栏不重复陈列）；个股监测经顶部搜索进入
// （/stock/:code 无默认标的，不设静态导航项）。

/** 移动端抽屉专用：桌面由 Header 图标承载，避免双入口重复。 */
const TOOL_MENU_ITEMS: MenuItem[] = [
  { key: '/skills', icon: <BlockOutlined />, label: '技能广场' },
  { key: '/kb', icon: <BookOutlined />, label: '知识库' },
  { key: '/screening', icon: <FilterOutlined />, label: 'AI 选股' },
  { key: '/calendar', icon: <CalendarOutlined />, label: '投资日历' },
]
const DETECTION_MENU_ITEMS: MenuItem[] = [
  { key: '/macro-monitor', icon: <GlobalOutlined />, label: '宏观指数' },
  { key: '/capital-flow', icon: <FundOutlined />, label: '资金流向' },
  { key: '/auction-review', icon: <ShopOutlined />, label: '集合竞价' },
  // 板块/个股异动合并为双 tab 页，page_event 跳转直达 /anomaly/sector|stock
  { key: '/anomaly', icon: <AlertOutlined />, label: '异动监测' },
  // 迭代 3：电报视图迁入资讯中心 /news（渠道监控 + AI 分级 + 三视图）
  { key: '/news', icon: <ThunderboltOutlined />, label: '资讯中心' },
]

const ANALYSIS_MENU_ITEMS: MenuItem[] = [
  { key: '/review', icon: <BarChartOutlined />, label: '每日复盘' },
  { key: '/chain', icon: <HeatMapOutlined />, label: '产业图谱' },
]

const ADMIN_MENU_ITEMS: MenuItem[] = [
  { key: '/admin', icon: <DashboardOutlined />, label: '管理总览' },
  { key: '/admin/users', icon: <TeamOutlined />, label: '用户管理' },
  { key: '/admin/user-groups', icon: <SafetyCertificateOutlined />, label: '用户组' },
  { key: '/admin/usage-dashboard', icon: <PieChartOutlined />, label: '用量看板' },
  // 股票管理与题材映射合并为双 tab 页（/admin/stocks?tab=stocks|concepts）
  { key: '/admin/stocks', icon: <BarChartOutlined />, label: '股票与题材' },
  { key: '/admin/reports', icon: <FileTextOutlined />, label: '报告管理' },
  { key: '/admin/news', icon: <ReadOutlined />, label: '资讯管理' },
  { key: '/admin/model-configs', icon: <RobotOutlined />, label: '模型配置' },
  { key: '/admin/knowledge-base', icon: <DatabaseOutlined />, label: '知识中心' },
  { key: '/admin/proxy-configs', icon: <CloudServerOutlined />, label: '代理配置' },
  { key: '/admin/ai-results', icon: <FileDoneOutlined />, label: '分析结果' },
  { key: '/admin/collector', icon: <PlayCircleOutlined />, label: '采集管理' },
  // 会话管理（D35）：交易 Agent 自动化任务执行轨迹（输入/KB/LLM/落库全过程）
  { key: '/admin/agent-runs', icon: <MessageOutlined />, label: '会话管理' },
  // 回放回测（方案 #12）：历史窗口回放实验（跑/评/学/验）
  { key: '/admin/backtest', icon: <ExperimentOutlined />, label: '回放回测' },
  { key: '/admin/social-tracking', icon: <WeiboOutlined />, label: '社媒追踪' },
]

const ADMIN_GROUP_KEY = 'admin-group'

function leafKeys(items: MenuItem[]): string[] {
  return items.flatMap((item) => {
    if (!item || !('key' in item)) return []
    const children =
      'children' in item && Array.isArray(item.children)
        ? leafKeys(item.children as MenuItem[])
        : []
    return [String(item.key), ...children]
  })
}

function resolveSelectedKey(pathname: string, keys: string[]): string {
  const matched = keys
    .filter((key) => key.startsWith('/'))
    .filter((key) => (key === '/' ? pathname === '/' : pathname.startsWith(key)))
  return matched.sort((a, b) => b.length - a.length)[0] ?? '/'
}

/** 给指定菜单项挂数字角标（采集健康故障数 / 待审批数，均 300s 轮询）。 */
function withBadge(
  items: MenuItem[],
  targetKey: string,
  label: string,
  badgeCount: number,
): MenuItem[] {
  return items.map((item) => {
    if (item && 'key' in item && item.key === targetKey) {
      return {
        ...item,
        label: (
          <span className="inline-flex items-center gap-2">
            {label}
            {badgeCount > 0 && <Badge count={badgeCount} size="small" />}
          </span>
        ),
      } as MenuItem
    }
    return item
  })
}

interface SidebarMenuProps {
  /** 导航后回调（移动端抽屉场景用于关闭抽屉）。 */
  onNavigate?: () => void
  collapsed?: boolean
  /** 追加「工具」分组（技能广场/知识库/AI 选股/投资日历）；仅移动端抽屉传入。 */
  showToolEntries?: boolean
}

export function SidebarMenu({ onNavigate, collapsed = false, showToolEntries = false }: SidebarMenuProps) {
  const navigate = useNavigate()
  const location = useLocation()
  const { isAdmin, user } = useAuthStore()

  const isAdminPath = location.pathname.startsWith('/admin')
  const [openKeys, setOpenKeys] = useState<string[]>(isAdminPath ? [ADMIN_GROUP_KEY] : [])
  const healthBadgeCount = useCollectorHealthBadgeCount(isAdmin)
  const pendingCount = usePendingCount(isAdmin).data ?? 0

  useEffect(() => {
    if (isAdminPath) {
      setOpenKeys((prev) => (prev.includes(ADMIN_GROUP_KEY) ? prev : [...prev, ADMIN_GROUP_KEY]))
    }
  }, [isAdminPath])

  // 设置组仅 admin 可见：个人设置/技能广场已上收右上角（头像下拉 / Header icon），
  // 侧边栏只留后台管理子菜单
  const settingsChildren: MenuItem[] = isAdmin
    ? [
        {
          key: ADMIN_GROUP_KEY,
          icon: <SettingOutlined />,
          label: '后台管理',
          // 点分组标题在展开/收起之外默认进入管理总览（onTitleClick 与
          // antd 默认 toggle 叠加生效，折叠弹出态同样走此行为）
          onTitleClick: () => {
            navigate('/admin')
            onNavigate?.()
          },
          children: withBadge(
            withBadge(
              ADMIN_MENU_ITEMS,
              '/admin/users',
              '用户管理',
              pendingCount,
            ),
            '/admin/collector',
            '采集管理',
            healthBadgeCount,
          ),
        } as MenuItem,
      ]
    : []

  const items: MenuItem[] = [
    { key: '/workbench', icon: <AppstoreOutlined />, label: '工作台' },
    { key: '/watchlist', icon: <StarOutlined />, label: '我的自选' },
    // 模拟交易：掘金仿真账户（多租户配置 + 人工交易；agent 交易后续批次接入）
    { key: '/paper-trade', icon: <MoneyCollectOutlined />, label: '模拟交易' },
    // 智体中枢：交易 Agent 闭环（仅 admin 可见，路由侧 ProtectedAdmin 双保险）
    ...(isAdmin
      ? [{ key: '/trading-agent', icon: <ThunderboltOutlined />, label: '智体中枢' } as MenuItem]
      : []),
    ...(showToolEntries
      ? [{ type: 'group', key: 'group-tools', label: '工具', children: TOOL_MENU_ITEMS } as MenuItem]
      : []),
    { type: 'group', key: 'group-detection', label: '监测', children: DETECTION_MENU_ITEMS },
    { type: 'group', key: 'group-analysis', label: '分析', children: ANALYSIS_MENU_ITEMS },
    { type: 'group', key: 'group-settings', label: '设置', children: settingsChildren },
  ]

  // 无权限的功能模块菜单整项隐藏（与 RequireFeature 路由守卫同源判定）
  const permittedItems = filterByFeature(items, user)

  // 折叠态下 AntD 的 type:'group' 项不可交互（点击分组图标无响应），
  // 拍平为叶子项让每个图标可点；后台管理是普通子菜单，保留为弹出菜单。
  const displayItems: MenuItem[] = collapsed
    ? permittedItems.flatMap((item) =>
        item && 'type' in item && item.type === 'group'
          ? (item.children as MenuItem[])
          : [item],
      )
    : permittedItems

  return (
    <div className="h-full flex flex-col bg-[#111318]">
      <div
        className={`h-14 flex items-center border-b border-gray-800 shrink-0 ${
          collapsed ? 'justify-center px-0' : 'px-4'
        }`}
      >
        {collapsed ? (
          <SidebarIconButton title="展开侧边栏" onClick={() => useSidebarStore.getState().toggleCollapsed()}>
            <MenuUnfoldOutlined />
          </SidebarIconButton>
        ) : (
          <>
            <div className="flex-1 min-w-0">
              <Brand showVersion />
            </div>
            <SidebarIconButton title="收起侧边栏" onClick={() => useSidebarStore.getState().toggleCollapsed()}>
              <MenuFoldOutlined />
            </SidebarIconButton>
          </>
        )}
      </div>
      <Menu
        theme="dark"
        mode="inline"
        inlineCollapsed={collapsed}
        selectedKeys={[resolveSelectedKey(location.pathname, leafKeys(items))]}
        openKeys={collapsed ? [] : openKeys}
        onOpenChange={(keys) => setOpenKeys(keys as string[])}
        items={displayItems}
        onClick={({ key }) => {
          if (key.startsWith('/')) {
            navigate(key)
            onNavigate?.()
          }
        }}
        className="!bg-transparent flex-1 overflow-y-auto"
        style={{ borderRight: 0 }}
      />
      {!collapsed && <SidebarReviewStatus />}
    </div>
  )
}

function SidebarIconButton({
  title,
  onClick,
  children,
}: {
  title: string
  onClick: () => void
  children: ReactNode
}) {
  return (
    <button
      type="button"
      title={title}
      onClick={onClick}
      className="flex items-center justify-center w-7 h-7 shrink-0 rounded text-[#8a8f98] transition-colors hover:bg-[#1c1f26] hover:text-[#f0f1f5]"
    >
      {children}
    </button>
  )
}

export function Sidebar() {
  const collapsed = useSidebarStore((s) => s.collapsed)
  const width = useSidebarStore((s) => s.width)
  const setWidth = useSidebarStore((s) => s.setWidth)

  // 右缘拖拽调宽：sidebar 贴视口左缘，宽度即鼠标 clientX；双击复位
  const startResize = (e: ReactMouseEvent) => {
    e.preventDefault()
    const onMove = (ev: MouseEvent) => setWidth(ev.clientX)
    const onUp = () => {
      window.removeEventListener('mousemove', onMove)
      window.removeEventListener('mouseup', onUp)
      document.body.style.cursor = ''
      document.body.style.userSelect = ''
    }
    document.body.style.cursor = 'col-resize'
    document.body.style.userSelect = 'none'
    window.addEventListener('mousemove', onMove)
    window.addEventListener('mouseup', onUp)
  }

  return (
    <aside
      className="relative hidden md:flex md:sticky md:top-0 md:h-dvh shrink-0 border-r border-gray-800 bg-[#111318] flex-col"
      style={{ width: collapsed ? SIDEBAR_COLLAPSED_WIDTH : width }}
    >
      <SidebarMenu collapsed={collapsed} />
      {!collapsed && (
        <div
          title="拖拽调整宽度 · 双击复位"
          onMouseDown={startResize}
          onDoubleClick={() => setWidth(SIDEBAR_DEFAULT_WIDTH)}
          className="absolute top-0 right-0 z-10 h-full w-[3px] cursor-col-resize transition-colors hover:bg-[rgba(94,106,210,0.5)]"
        />
      )}
    </aside>
  )
}
