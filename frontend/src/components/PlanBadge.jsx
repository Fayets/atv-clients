import { formatPlan } from '../utils/format'
import styles from './PlanBadge.module.css'

const PLAN_CLASS = {
  entry: styles.entry,
  mid: styles.mid,
  high: styles.high,
  boost: styles.boost,
  mentoria: styles.mentoria,
  advantage: styles.advantage,
  '2k': styles.advantage,
  dfy: styles.high,
  juan_ai_mensual: styles.sistema,
  juan_ai_anual: styles.sistema,
  leverage_mensual: styles.sistema,
  leverage_anual: styles.sistema,
}

export default function PlanBadge({ plan }) {
  return (
    <span className={`${styles.badge} ${PLAN_CLASS[plan] || styles.boost}`}>
      {formatPlan(plan)}
    </span>
  )
}
