import { Link } from "react-router-dom"

/** The question-mark icon used for the documentation entry and its shortcuts. */
export function HelpIcon({ className = "h-5 w-5" }: { className?: string }) {
  return (
    <svg
      aria-hidden="true"
      className={className}
      fill="none"
      viewBox="0 0 24 24"
      stroke="currentColor"
      strokeWidth="1.8"
    >
      <path
        strokeLinecap="round"
        strokeLinejoin="round"
        d="M9.09 9a3 3 0 1 1 5.82 1c0 2-3 2-3 4"
      />
      <path strokeLinecap="round" strokeLinejoin="round" d="M12 17.25h.008v.008H12z" />
      <path
        strokeLinecap="round"
        strokeLinejoin="round"
        d="M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0Z"
      />
    </svg>
  )
}

/** Small page-header action that opens the built-in user guide. */
export function HelpLink() {
  return (
    <Link className="btn-secondary btn-sm" title="Открыть документацию" to="/help">
      <HelpIcon className="h-4 w-4" />
      Документация
    </Link>
  )
}
