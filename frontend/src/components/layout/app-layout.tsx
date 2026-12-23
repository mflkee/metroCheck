import type { ReactNode } from "react"
import { CalendarClock, FileCheck2, FileText } from "lucide-react"
import { Outlet } from "react-router-dom"
import { AppShell, type NavSection } from "@/components/app-shell"
import { AccountMenu } from "@/components/layout/account-menu"
import { HelpIcon } from "@/components/layout/help-link"
import { VersionBadgeWithHistory } from "@/components/version-history"
import { HealthIndicator } from "@/components/layout/health-indicator"

/**
 * The navigation is data: the shell (from `@metro/app-shell`) renders whatever it is
 * handed, so the app keeps only its own list and its own icons.
 */
const NAV: NavSection[] = [
  {
    items: [
      {
        to: "/",
        label: "Проверка протоколов",
        description: "Очередь, запуск и отчёты",
        icon: <FileText className="h-5 w-5" />,
        end: true,
      },
      {
        to: "/precheck",
        label: "Перед АРШИНом",
        description: "Проверка пачки перед загрузкой",
        icon: <FileCheck2 className="h-5 w-5" />,
      },
    ],
  },
  {
    label: "Настройки",
    items: [
      {
        to: "/scheduler",
        label: "Планировщик",
        description: "Расписание и email-отчёты",
        icon: <CalendarClock className="h-5 w-5" />,
      },
    ],
  },
]

const HELP_SECTION: NavSection = {
  label: "Справка",
  items: [
    {
      to: "/help",
      label: "Документация",
      description: "Как всё устроено и что проверяется",
      icon: <HelpIcon />,
    },
  ],
}

export function AppLayout({ children }: { children?: ReactNode }) {
  return (
    <AppShell
      brand="metroCheck"
      brandTo="/"
      help={HELP_SECTION}
      mobileNavTitle="metroCheck"
      nav={NAV}
      statusIndicator={<HealthIndicator />}
      topbarActions={<AccountMenu />}
      versionBadge={<VersionBadgeWithHistory />}
    >
      {children ?? <Outlet />}
    </AppShell>
  )
}
