import { Link } from 'react-router-dom'
import type { Capability, Decision } from '../types'

const ACTION_LABELS: Record<string, string> = { deploy: 'деплоя', rollback: 'отката' }

// Подсказка до отказа сервера: выполнение требует L4 и одобрения, выданного при
// текущей версии уровня. Само разрешение проверяет сервер.
export function LevelWarning({ capability, decision }: {
  capability: Capability | undefined
  decision: Decision | null
}) {
  if (!capability || decision?.decision === 'rejected' || decision?.consumed) return null
  const action = ACTION_LABELS[capability.action] ?? capability.action
  const levels = <Link to="/capabilities/view">«Уровни»</Link>

  if (capability.current_level < 4) {
    return (
      <div className="message warning" role="status">
        <b>Возможность {action} на L{capability.current_level}, выполнение требует L4.</b>{' '}
        {decision
          ? 'Выполнить это одобрение не получится.'
          : 'Одобрить можно, но выполнить такое одобрение не получится.'}{' '}
        Сначала повысьте уровень на странице {levels}, затем сделайте новый анализ и одобрение.
      </div>
    )
  }
  if (decision?.capability_version !== undefined && decision.capability_version !== capability.version) {
    return (
      <div className="message warning" role="status">
        <b>Одобрение устарело:</b> уровень {action} менялся после него, поэтому выполнить его не получится.
        Сделайте новый анализ этого коммита и одобрите его.
      </div>
    )
  }
  return null
}
