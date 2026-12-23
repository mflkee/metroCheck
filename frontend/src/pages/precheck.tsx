import { useCallback, useEffect, useRef, useState } from "react"
import { Download, FileCheck2, Loader2, RefreshCw, Trash2, Upload } from "lucide-react"
import { toast } from "sonner"
import { PageHeader } from "@/components/ui/page-header"
import { TONE_TEXT, ToneBadge, type Tone } from "@/components/tone-badge"
import { Select, type SelectOption } from "@/components/ui/select"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import * as api from "@/lib/api"

function formatSize(bytes: number): string {
  if (bytes < 1024) return `${bytes} Б`
  if (bytes < 1024 * 1024) return `${Math.round(bytes / 1024)} КБ`
  return `${(bytes / 1024 / 1024).toFixed(1)} МБ`
}

function profileLabel(profile: string): string {
  return profile === "mvp" ? "базовый" : "полный"
}

const LEVEL_LABEL: Record<string, string> = {
  "ошибка": "Ошибка",
  "предупреждение": "Предупреждение",
  "инфо": "Справка",
}

function levelTone(level: string): Tone {
  if (level === "ошибка") return "red"
  if (level === "предупреждение") return "amber"
  if (level === "инфо") return "blue"
  return "gray"
}

type IssueFilter = "issues" | "errors" | "warnings" | "info" | "all"

function IssuePanel({ issues, title = "Замечания" }: { issues: api.PrecheckIssue[]; title?: string }) {
  const [filter, setFilter] = useState<IssueFilter>("issues")
  const counts = {
    errors: issues.filter((issue) => issue.level === "ошибка").length,
    warnings: issues.filter((issue) => issue.level === "предупреждение").length,
    info: issues.filter((issue) => issue.level === "инфо").length,
  }
  const filtered = issues.filter((issue) => {
    if (filter === "all") return true
    if (filter === "errors") return issue.level === "ошибка"
    if (filter === "warnings") return issue.level === "предупреждение"
    if (filter === "info") return issue.level === "инфо"
    return issue.level === "ошибка" || issue.level === "предупреждение"
  })
  const options: SelectOption[] = [
    { value: "issues", label: `Ошибки и предупреждения (${counts.errors + counts.warnings})` },
    { value: "errors", label: `Только ошибки (${counts.errors})` },
    { value: "warnings", label: `Только предупреждения (${counts.warnings})` },
    { value: "info", label: `Справка (${counts.info})` },
    { value: "all", label: `Все (${issues.length})` },
  ]

  return (
    <div className="mt-3 space-y-2">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h4 className="text-sm font-semibold text-ink">{title}</h4>
        <Select
          ariaLabel="Фильтр замечаний"
          className="w-72"
          compact
          options={options}
          value={filter}
          onChange={(next) => setFilter(next as IssueFilter)}
        />
      </div>
      {filtered.length === 0 ? (
        <p className="text-sm text-steel">
          {issues.length === 0
            ? "Замечаний нет."
            : "Замечаний выбранного уровня нет — переключите фильтр."}
        </p>
      ) : (
        <div className="max-h-96 overflow-auto rounded-lg border border-line">
          <table className="w-full text-xs">
            <thead className="sticky top-0 bg-background text-left text-steel">
              <tr>
                <th className="px-2 py-1.5">Уровень</th>
                <th className="px-2 py-1.5">Файл</th>
                <th className="px-2 py-1.5 text-right">Стр.</th>
                <th className="px-2 py-1.5">ОТ</th>
                <th className="px-2 py-1.5">Заводской №</th>
                <th className="px-2 py-1.5">Проверка</th>
                <th className="px-2 py-1.5">Что не так</th>
              </tr>
            </thead>
            <tbody>
              {filtered.map((issue, index) => (
                <tr
                  className="border-t border-line align-top"
                  key={`${issue.file}-${issue.row}-${issue.rule}-${issue.column}-${index}`}
                >
                  <td className="px-2 py-1.5">
                    <ToneBadge tone={levelTone(issue.level)}>
                      {LEVEL_LABEL[issue.level] ?? issue.level}
                    </ToneBadge>
                  </td>
                  <td className="px-2 py-1.5 text-steel">{issue.file || "—"}</td>
                  <td className="px-2 py-1.5 text-right text-steel">{issue.row || "—"}</td>
                  <td className="px-2 py-1.5 text-steel">{issue.ot || "—"}</td>
                  <td className="px-2 py-1.5 text-steel">{issue.mi_number || "—"}</td>
                  <td className="px-2 py-1.5 text-steel">
                    <div>{issue.column || "—"}</div>
                    <div className="text-[10px] opacity-75">{issue.rule}</div>
                  </td>
                  <td className="px-2 py-1.5 text-ink">
                    <div>{issue.message}</div>
                    {issue.hint && <div className="mt-0.5 text-steel">→ {issue.hint}</div>}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  )
}

export function PrecheckPage() {
  const [files, setFiles] = useState<File[]>([])
  const [profile, setProfile] = useState<"mvp" | "full">("mvp")
  const [online, setOnline] = useState(true)
  const [running, setRunning] = useState(false)
  const [result, setResult] = useState<api.PrecheckRunResult | null>(null)
  const [runs, setRuns] = useState<api.PrecheckRunItem[]>([])
  const [users, setUsers] = useState<api.PrecheckRunUser[]>([])
  const [userFilter, setUserFilter] = useState("__all__")
  const [reference, setReference] = useState<api.PrecheckReference | null>(null)
  const [ots, setOts] = useState("")
  const [syncing, setSyncing] = useState(false)
  const [syncingMods, setSyncingMods] = useState(false)
  const [dragging, setDragging] = useState(false)
  const [rejected, setRejected] = useState<string[]>([])
  const [detail, setDetail] = useState<api.PrecheckRunDetail | null>(null)
  const [detailOpen, setDetailOpen] = useState(false)
  const [detailLoadingId, setDetailLoadingId] = useState<number | null>(null)
  const inputRef = useRef<HTMLInputElement>(null)

  const loadHistory = useCallback(async () => {
    try {
      const filter = userFilter === "__all__" ? null : userFilter
      const [items, ref, userStats] = await Promise.all([
        api.getPrecheckRuns(50, filter),
        api.getPrecheckReference(),
        api.getPrecheckRunUsers(),
      ])
      setRuns(items)
      setReference(ref)
      setUsers(userStats)
    } catch {
      // история не критична для работы страницы
    }
  }, [userFilter])

  useEffect(() => {
    void loadHistory()
  }, [loadHistory])

  function addFiles(list: FileList | null) {
    if (!list) return
    const next = [...files]
    const bad: string[] = []
    for (const file of Array.from(list)) {
      const name = file.name.toLowerCase()
      if (name.endsWith(".xls")) {
        bad.push(`${file.name} — старый формат .xls, сохраните как .xlsm или .xlsx`)
        continue
      }
      if (!/\.(xlsm|xlsx|xml)$/.test(name)) {
        bad.push(`${file.name} — нужен .xlsm, .xlsx или .xml`)
        continue
      }
      if (!next.some((f) => f.name === file.name && f.size === file.size)) next.push(file)
    }
    setRejected(bad)
    if (bad.length) toast.error(bad[0], { duration: 8000 })
    else if (next.length > files.length) toast.success(`Добавлено: ${next.length - files.length}`)
    setFiles(next)
  }

  async function run() {
    if (files.length === 0) {
      toast.error("Добавьте файл пачки")
      return
    }
    setRunning(true)
    setResult(null)
    try {
      const data = await api.runPrecheck(files, { profile, online })
      setResult(data)
      toast.success(
        data.totals.errors > 0
          ? `Найдено ошибок: ${data.totals.errors}`
          : data.totals.warnings > 0
            ? `Предупреждений: ${data.totals.warnings}`
            : "Замечаний нет — пачка прошла проверку",
      )
      void loadHistory()
    } catch (error) {
      toast.error(error instanceof Error ? error.message : "Проверка не удалась")
    } finally {
      setRunning(false)
    }
  }

  async function download(runId: number) {
    try {
      await api.downloadPrecheckReport(runId)
    } catch {
      toast.error("Не удалось скачать отчёт")
    }
  }

  async function openRun(runId: number) {
    setDetailLoadingId(runId)
    try {
      const data = await api.getPrecheckRun(runId)
      setDetail(data)
      setDetailOpen(true)
    } catch {
      toast.error("Не удалось загрузить детали проверки")
    } finally {
      setDetailLoadingId(null)
    }
  }

  async function syncReference() {
    if (!ots.trim()) {
      toast.error("Укажите номера ОТ для обновления справочника")
      return
    }
    setSyncing(true)
    try {
      const stats = await api.syncPrecheckReference(ots)
      const notFound = (stats.not_found_ots as string[] | undefined) ?? []
      const errors = (stats.error_ots as string[] | undefined) ?? []
      let message = `Обновлено: ${stats.saved ?? 0}`
      if (notFound.length) message += `, не найдено: ${notFound.join(", ")}`
      if (errors.length) message += `, не загружено: ${errors.join(", ")}`
      toast.success(message)
      setOts("")
      void loadHistory()
    } catch (error) {
      toast.error(error instanceof Error ? error.message : "Не удалось обновить справочник")
    } finally {
      setSyncing(false)
    }
  }

  async function syncMods() {
    setSyncingMods(true)
    try {
      const stats = await api.syncPrecheckMods(ots)
      const saved = stats.saved ?? 0
      const noSpec = stats.no_spec ?? 0
      const errors = stats.errors ?? 0
      toast.success(
        `Модификации: типов ${stats.requested ?? 0}, сохранено ${saved}` +
          (noSpec ? `, без описания ${noSpec}` : "") +
          (errors ? `, ошибок ${errors}` : ""),
      )
      setOts("")
      void loadHistory()
    } catch (error) {
      toast.error(error instanceof Error ? error.message : "Не удалось обновить модификации")
    } finally {
      setSyncingMods(false)
    }
  }

  const userOptions: SelectOption[] = [
    {
      value: "__all__",
      label: `Все пользователи (${users.reduce((sum, item) => sum + item.count, 0)})`,
    },
    ...users.map((item) => ({
      value: item.user ?? "__none__",
      label: `${item.user ?? "Без пользователя"} (${item.count})`,
    })),
  ]

  return (
    <div className="space-y-6">
      <PageHeader
        title="Перед АРШИНом"
        description="Проверка пачки перед загрузкой: обязательные поля и условия среды, МПИ, тип СИ, имя файла, XML-схема"
      />

      <div className="grid gap-4 lg:grid-cols-3">
        <section className="section-card lg:col-span-2">
          <h3 className="text-lg font-semibold text-ink">Файлы пачки</h3>
          <p className="mt-1 text-sm text-steel">
            Перетащите файлы или выберите их вручную. Можно загрузить пачку (.xlsm) и её XML
            вместе — тогда проверится и состав.
          </p>

          <div
            className={
              "mt-4 flex flex-col items-center justify-center gap-2 rounded-lg border-2 " +
              "border-dashed p-6 text-center transition-colors " +
              (dragging ? "border-[var(--success)]" : "border-line")
            }
            onDragOver={(event) => {
              event.preventDefault()
              setDragging(true)
            }}
            onDragLeave={() => setDragging(false)}
            onDrop={(event) => {
              event.preventDefault()
              setDragging(false)
              addFiles(event.dataTransfer.files)
            }}
          >
            <Upload className="h-6 w-6 text-steel" />
            <p className="text-sm text-steel">
              Перетащите сюда файлы или{" "}
              <button
                className={TONE_TEXT.green + " underline"}
                type="button"
                onClick={() => inputRef.current?.click()}
              >
                выберите
              </button>
            </p>
            <input
              ref={inputRef}
              accept=".xlsm,.xlsx,.xml,.xls"
              className="hidden"
              multiple
              type="file"
              onChange={(event) => addFiles(event.target.files)}
            />
          </div>

          {files.length > 0 ? (
            <div className="mt-3 rounded-lg border border-[var(--success)] p-3">
              <div className="flex items-center justify-between gap-2">
                <span className="text-sm font-semibold text-ink">
                  Выбрано файлов: {files.length}
                </span>
                <button
                  className="text-xs text-steel underline"
                  type="button"
                  onClick={() => setFiles([])}
                >
                  очистить
                </button>
              </div>
              <ul className="mt-2 space-y-1">
                {files.map((file) => (
                  <li
                    className="flex items-center justify-between gap-2 rounded border border-line px-2 py-1.5"
                    key={file.name + file.size}
                  >
                    <span className="flex min-w-0 items-center gap-2">
                      <FileCheck2 className="h-4 w-4 shrink-0 text-[var(--success)]" />
                      <span className="truncate text-sm text-ink">{file.name}</span>
                    </span>
                    <span className="flex shrink-0 items-center gap-2 text-xs text-steel">
                      {formatSize(file.size)}
                      <button
                        aria-label="Убрать файл"
                        className="btn-secondary btn-sm"
                        type="button"
                        onClick={() => setFiles(files.filter((f) => f !== file))}
                      >
                        <Trash2 className="h-4 w-4" />
                      </button>
                    </span>
                  </li>
                ))}
              </ul>
            </div>
          ) : (
            <p className="mt-3 text-sm text-steel">
              Файлы не выбраны. Перетащите пачку в рамку выше или нажмите «выберите».
            </p>
          )}

          {rejected.length > 0 && (
            <div className="mt-2 rounded-lg border border-[var(--danger)] p-2 text-xs text-[var(--danger-text)]">
              {rejected.map((item) => (
                <div key={item}>{item}</div>
              ))}
            </div>
          )}

          <div className="mt-4 flex flex-wrap items-center gap-4">
            <label className="flex items-center gap-2 text-sm text-steel">
              <input
                checked={online}
                className="h-4 w-4"
                type="checkbox"
                onChange={(event) => setOnline(event.target.checked)}
              />
              догружать новые типы СИ из АРШИН
            </label>
            <label className="flex items-center gap-2 text-sm text-steel">
              <input
                checked={profile === "full"}
                className="h-4 w-4"
                type="checkbox"
                onChange={(event) => setProfile(event.target.checked ? "full" : "mvp")}
              />
              полный набор проверок
            </label>
          </div>

          <div className="mt-4 flex flex-wrap gap-2">
            <button
              className="btn-primary"
              disabled={running || files.length === 0}
              type="button"
              onClick={run}
            >
              {running ? (
                <>
                  <Loader2 className="mr-2 h-4 w-4 animate-spin" /> Проверяю…
                </>
              ) : (
                <>
                  <FileCheck2 className="mr-2 h-4 w-4" /> Проверить
                </>
              )}
            </button>
            {result && (
              <button
                className="btn-secondary"
                type="button"
                onClick={() => void download(result.run_id)}
              >
                <Download className="mr-2 h-4 w-4" /> Скачать отчёт
              </button>
            )}
          </div>
        </section>

        <section className="section-card">
          <h3 className="text-lg font-semibold text-ink">Справочник типов СИ</h3>
          <p className="mt-1 text-sm text-steel">
            {reference
              ? `${reference.types} типов · ${reference.mpi} интервалов · ${reference.meth} методик · ${reference.mods} модификаций`
              : "загрузка…"}
          </p>
          <p className="mt-2 text-xs text-steel">
            Типы, МПИ и методики пополняются автоматически при проверке (если включена
            догрузка). Модификации берутся из описаний типов (PDF) — их можно пересобрать
            вручную по списку ОТ.
          </p>
          <textarea
            className="form-input mt-3 h-24 w-full"
            placeholder="32854-13, 10135-15, 25913-08…"
            value={ots}
            onChange={(event) => setOts(event.target.value)}
          />
          <div className="mt-2 flex flex-wrap gap-2">
            <button
              className="btn-secondary btn-sm"
              disabled={syncing}
              type="button"
              onClick={syncReference}
            >
              <RefreshCw className={(syncing ? "animate-spin " : "") + "mr-2 h-4 w-4"} />
              Обновить справочник
            </button>
            <button
              className="btn-secondary btn-sm"
              disabled={syncingMods}
              type="button"
              onClick={syncMods}
            >
              <RefreshCw className={(syncingMods ? "animate-spin " : "") + "mr-2 h-4 w-4"} />
              Обновить модификации
            </button>
          </div>
        </section>
      </div>

      {result && (
        <section className="section-card">
          <div className="flex flex-wrap items-center justify-between gap-3">
            <h3 className="text-lg font-semibold text-ink">Результат проверки</h3>
            <div className="flex items-center gap-2 text-sm">
              <ToneBadge tone="blue">записей: {result.totals.rows}</ToneBadge>
              <ToneBadge tone={result.totals.errors > 0 ? "red" : "green"}>
                ошибок: {result.totals.errors}
              </ToneBadge>
              <ToneBadge tone={result.totals.warnings > 0 ? "amber" : "green"}>
                предупреждений: {result.totals.warnings}
              </ToneBadge>
            </div>
          </div>

          <table className="mt-3 w-full text-sm">
            <thead className="text-left text-steel">
              <tr>
                <th className="py-1">Файл</th>
                <th className="py-1">Лист</th>
                <th className="py-1 text-right">Записей</th>
                <th className="py-1 text-right">Ошибок</th>
                <th className="py-1 text-right">Предупр.</th>
              </tr>
            </thead>
            <tbody>
              {result.files.map((file) => (
                <tr className="border-t border-line" key={file.name}>
                  <td className="py-1 text-ink">{file.name}</td>
                  <td className="py-1 text-steel">{file.sheet}</td>
                  <td className="py-1 text-right">{file.rows}</td>
                  <td className={"py-1 text-right " + (file.errors ? TONE_TEXT.red : "text-steel")}>
                    {file.errors}
                  </td>
                  <td
                    className={"py-1 text-right " + (file.warnings ? TONE_TEXT.amber : "text-steel")}
                  >
                    {file.warnings}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>

          {result.issues && result.issues.length > 0 && <IssuePanel issues={result.issues} />}

          {result.reference && (
            result.reference.not_found_ots.length > 0
            || result.reference.error_ots.length > 0
            || result.reference.skipped_missing.length > 0
              ? (
                <div className="mt-3 rounded-lg border border-[var(--warning)] p-3 text-sm">
                  <p className="font-medium text-[var(--warning)]">Справочник типов СИ</p>
                  <p className="mt-1 text-steel">
                    Загружено {result.reference.loaded} из {result.reference.requested} типов
                    {result.reference.refreshed > 0 ? `, догружено ${result.reference.refreshed}` : ""}.
                  </p>
                  {result.reference.not_found_ots.length > 0 && (
                    <p className="mt-1 text-[var(--danger-text)]">
                      Не найдено в АРШИН: {result.reference.not_found_ots.join(", ")}
                    </p>
                  )}
                  {result.reference.error_ots.length > 0 && (
                    <p className="mt-1 text-[var(--warning)]">
                      Не удалось загрузить: {result.reference.error_ots.join(", ")}
                    </p>
                  )}
                  {result.reference.skipped_missing.length > 0 && (
                    <p className="mt-1 text-steel">
                      Не проверялись (лимит): {result.reference.skipped_missing.join(", ")}
                    </p>
                  )}
                </div>
              )
              : (
                <p className="mt-3 text-sm text-[var(--success)]">
                  Справочник: все {result.reference.loaded} типов загружены.
                </p>
              )
          )}

          {result.calendar && (
            <p
              className={
                "mt-3 text-sm " +
                (result.calendar.failed_years.length ? "text-[var(--warning)]" : "text-steel")
              }
            >
              Производственный календарь:{" "}
              {result.calendar.checked ? "проверен" : "не проверялся"}
              {result.calendar.nonworking_dates > 0
                ? `, нерабочих дат — ${result.calendar.nonworking_dates}`
                : ""}
              {result.calendar.failed_years.length > 0
                ? `; нет данных на ${result.calendar.failed_years.join(", ")}`
                : ""}
              .
            </p>
          )}

          {result.skipped.length > 0 && (
            <div className="mt-3 rounded-lg border border-[var(--warning)] p-3 text-sm">
              <p className="font-medium text-[var(--warning)]">Пропущенные файлы</p>
              <ul className="mt-1 list-disc pl-5 text-steel">
                {result.skipped.map((item) => (
                  <li key={item}>{item}</li>
                ))}
              </ul>
            </div>
          )}
        </section>
      )}

      <section className="section-card">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div>
            <h3 className="text-lg font-semibold text-ink">История проверок</h3>
            <p className="mt-1 text-sm text-steel">
              Проверки из базы: кто запускал, какие файлы и что нашли. Детали сохраняются
              в базе и остаются доступными дольше отчёта.
            </p>
          </div>
          <Select
            ariaLabel="Фильтр по пользователю"
            className="w-72"
            compact
            options={userOptions}
            value={userFilter}
            onChange={setUserFilter}
          />
        </div>

        {runs.length === 0 ? (
          <p className="mt-2 text-sm text-steel">Пока пусто — проверок ещё не было.</p>
        ) : (
          <div className="mt-3 overflow-x-auto">
            <table className="w-full text-sm">
              <thead className="text-left text-steel">
                <tr>
                  <th className="py-1">Когда</th>
                  <th className="py-1">Кто</th>
                  <th className="py-1">Профиль</th>
                  <th className="py-1">Файлы</th>
                  <th className="py-1 text-right">Записей</th>
                  <th className="py-1 text-right">Ошибок</th>
                  <th className="py-1 text-right">Предупр.</th>
                  <th className="py-1" />
                </tr>
              </thead>
              <tbody>
                {runs.map((run) => (
                  <tr className="border-t border-line" key={run.id}>
                    <td className="py-1 whitespace-nowrap text-ink">{run.created_at}</td>
                    <td className="py-1 text-steel">{run.user ?? "—"}</td>
                    <td className="py-1 text-steel">{profileLabel(run.profile)}</td>
                    <td className="max-w-[280px] py-1 text-steel">
                      {run.files && run.files.length > 0 ? (
                        <span
                          className="block truncate"
                          title={run.files.map((file) => file.name).join("\n")}
                        >
                          {run.files[0].name}
                          {run.files.length > 1 ? ` +${run.files.length - 1}` : ""}
                        </span>
                      ) : (
                        "—"
                      )}
                    </td>
                    <td className="py-1 text-right">{run.rows}</td>
                    <td className={"py-1 text-right " + (run.errors ? TONE_TEXT.red : "text-steel")}>
                      {run.errors}
                    </td>
                    <td
                      className={"py-1 text-right " + (run.warnings ? TONE_TEXT.amber : "text-steel")}
                    >
                      {run.warnings}
                    </td>
                    <td className="py-1">
                      <div className="flex justify-end gap-1">
                        <button
                          className="btn-secondary btn-sm"
                          disabled={detailLoadingId === run.id}
                          type="button"
                          onClick={() => void openRun(run.id)}
                        >
                          {detailLoadingId === run.id ? (
                            <Loader2 className="h-4 w-4 animate-spin" />
                          ) : (
                            "Подробнее"
                          )}
                        </button>
                        {run.report_available && (
                          <button
                            aria-label="Скачать отчёт"
                            className="btn-secondary btn-sm"
                            type="button"
                            onClick={() => void download(run.id)}
                          >
                            <Download className="h-4 w-4" />
                          </button>
                        )}
                      </div>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>

      <Dialog open={detailOpen} onOpenChange={setDetailOpen}>
        <DialogContent className="max-h-[88vh] overflow-y-auto sm:max-w-5xl">
          {detail && (
            <>
              <DialogHeader>
                <DialogTitle>Проверка от {detail.created_at}</DialogTitle>
                <DialogDescription>
                  {detail.user ?? "без пользователя"} · профиль: {profileLabel(detail.profile)}
                </DialogDescription>
              </DialogHeader>

              <div className="flex flex-wrap items-center justify-between gap-2 text-sm">
                <div className="flex flex-wrap items-center gap-2">
                  <ToneBadge tone="blue">записей: {detail.rows}</ToneBadge>
                  <ToneBadge tone={detail.errors > 0 ? "red" : "green"}>
                    ошибок: {detail.errors}
                  </ToneBadge>
                  <ToneBadge tone={detail.warnings > 0 ? "amber" : "green"}>
                    предупреждений: {detail.warnings}
                  </ToneBadge>
                </div>
                {detail.report_available && (
                  <button
                    className="btn-secondary btn-sm"
                    type="button"
                    onClick={() => void download(detail.id)}
                  >
                    <Download className="mr-2 h-4 w-4" /> Скачать отчёт
                  </button>
                )}
              </div>

              {detail.files.length > 0 && (
                <table className="w-full text-sm">
                  <thead className="text-left text-steel">
                    <tr>
                      <th className="py-1">Файл</th>
                      <th className="py-1">Лист</th>
                      <th className="py-1 text-right">Записей</th>
                      <th className="py-1 text-right">Ошибок</th>
                      <th className="py-1 text-right">Предупр.</th>
                    </tr>
                  </thead>
                  <tbody>
                    {detail.files.map((file) => (
                      <tr className="border-t border-line" key={file.name}>
                        <td className="py-1 text-ink">{file.name}</td>
                        <td className="py-1 text-steel">{file.sheet}</td>
                        <td className="py-1 text-right">{file.rows}</td>
                        <td
                          className={
                            "py-1 text-right " + (file.errors ? TONE_TEXT.red : "text-steel")
                          }
                        >
                          {file.errors}
                        </td>
                        <td
                          className={
                            "py-1 text-right " +
                            (file.warnings ? TONE_TEXT.amber : "text-steel")
                          }
                        >
                          {file.warnings}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              )}

              {!detail.has_details ? (
                <p className="rounded-lg border border-line p-3 text-sm text-steel">
                  Детали этой проверки не сохранены: она выполнена до появления истории
                  замечаний в базе. Доступен только отчёт (если ещё не удалён).
                </p>
              ) : (
                <IssuePanel issues={detail.issues} title="Замечания проверки" />
              )}

              {detail.calendar && (
                <p className="text-sm text-steel">
                  Производственный календарь:{" "}
                  {detail.calendar.checked ? "проверен" : "не проверялся"}
                  {detail.calendar.failed_years.length > 0
                    ? `; нет данных на ${detail.calendar.failed_years.join(", ")}`
                    : ""}
                  .
                </p>
              )}
            </>
          )}
        </DialogContent>
      </Dialog>
    </div>
  )
}
