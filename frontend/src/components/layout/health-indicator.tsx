import { useHealth } from "@/state/health"

/**
 * The ARSHIN health dot of the top bar. Unlike the full system card it deliberately
 * ignores the LK token: an expired token is a warning for the next LK phase, not a
 * reason to paint the whole service red.
 */
export function HealthIndicator() {
  const { data } = useHealth()
  const arshin = data?.systems?.arshin_api
  const status = arshin?.status
  const online = status === "ok"
  const known = status != null
  const title = !known ? "Проверяем Аршин" : online ? "Аршин доступен" : "Аршин недоступен"

  return (
    <div
      aria-label={title}
      className={[
        "hidden shrink-0 items-center gap-2 text-xs font-medium sm:inline-flex",
        online
          ? "text-[var(--success)]"
          : known
            ? "text-[var(--danger-text)]"
            : "text-steel",
      ].join(" ")}
      title={title}
    >
      <span
        aria-hidden="true"
        className={[
          "h-2 w-2 rounded-full",
          online ? "bg-[var(--success)]" : known ? "bg-[var(--danger)]" : "bg-steel/45",
        ].join(" ")}
      />
      <span className="whitespace-nowrap">Аршин</span>
    </div>
  )
}
