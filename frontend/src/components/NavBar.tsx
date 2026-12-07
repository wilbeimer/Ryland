import './NavBar.css'

/** Order: middle tabs, then Generate (2nd from right), Account/profile (rightmost). */
const NAV_ITEMS = [
  { label: 'Courses', available: true },
  { label: 'Calendar', available: true },
  { label: 'Quizzes', available: false },
  { label: 'Generate', available: true },
  { label: 'Account', available: true },
] as const

export type NavLabel = (typeof NAV_ITEMS)[number]['label'] | 'Review'

type NavBarProps = {
  active?: NavLabel
  onNavigate?: (label: NavLabel) => void
  showAdmin?: boolean
}

export function NavBar({
  active = 'Courses',
  onNavigate,
  showAdmin = false,
}: NavBarProps) {
  return (
    <nav className="nav-bar" aria-label="Primary">
      <ul className="nav-bar__list">
        {showAdmin && (
          <li>
            <button
              type="button"
              className={
                active === 'Review'
                  ? 'nav-bar__item nav-bar__item--active'
                  : 'nav-bar__item'
              }
              aria-current={active === 'Review' ? 'page' : undefined}
              onClick={() => onNavigate?.('Review')}
            >
              Review
            </button>
          </li>
        )}
        {NAV_ITEMS.map(({ label, available }) => {
          const isActive = label === active

          if (!available) {
            return (
              <li key={label}>
                <span className="nav-bar__item nav-bar__item--disabled">
                  {label}
                  <span className="visually-hidden"> (coming soon)</span>
                </span>
              </li>
            )
          }

          return (
            <li key={label}>
              <button
                type="button"
                className={
                  isActive
                    ? 'nav-bar__item nav-bar__item--active'
                    : 'nav-bar__item'
                }
                aria-current={isActive ? 'page' : undefined}
                onClick={() => onNavigate?.(label)}
              >
                {label}
              </button>
            </li>
          )
        })}
      </ul>
    </nav>
  )
}
