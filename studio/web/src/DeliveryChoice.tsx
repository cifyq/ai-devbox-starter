import { useId } from 'react'

export type DeliveryMode = 'diff' | 'draft-pr' | 'approved-pr' | 'merge-pr'

export const deliveryChoices: Record<DeliveryMode, { title: string; description: string; pullRequest: boolean }> = {
  diff: {
    title: 'Yalnızca kod farkı', pullRequest: false,
    description: 'Depoya hiçbir şey gönderilmez. Değişikliği indirilebilir kod farkı olarak alırsınız.',
  },
  'draft-pr': {
    title: 'Taslak çekme isteği', pullRequest: true,
    description: 'Testler ve inceleme geçince hedef dala taslak çekme isteği açılır. Birleştirmeyi siz yaparsınız.',
  },
  'approved-pr': {
    title: 'Onaydan sonra çekme isteği', pullRequest: true,
    description: 'Siz onayladıktan sonra çekme isteği açılır.',
  },
  'merge-pr': {
    title: 'Hedef dala birleştir', pullRequest: true,
    description: 'Testler ve inceleme geçince çekme isteği açılır ve hedef dala otomatik birleştirilir. Dal koruması ve sağlayıcı denetimleri uygulanır.',
  },
}

export const deliveryModeLabels: Record<string, string> = {
  diff: 'Kod farkı', 'draft-pr': 'Taslak çekme isteği', 'approved-pr': 'Onaydan sonra çekme isteği', 'merge-pr': 'Hedef dala birleştir',
}

export const pullRequestUnavailable = 'Bu seçenek için bir GitHub deposu ve yazma izni gerekir.'

export function DeliveryChoice({ legend = 'Teslimat', modes, value, onChange, disabled = false, pullRequestsDisabled = false }: {
  legend?: string; modes: DeliveryMode[]; value: string; onChange: (mode: DeliveryMode) => void
  disabled?: boolean; pullRequestsDisabled?: boolean
}) {
  const name = useId()
  return <fieldset className="delivery-choice" disabled={disabled}>
    <legend>{legend}</legend>
    <div className="delivery-choice-cards">
      {modes.map(mode => {
        const choice = deliveryChoices[mode]
        const unavailable = pullRequestsDisabled && choice.pullRequest && value !== mode
        const id = `${name}-${mode}`
        return <label className="delivery-card" key={mode} data-selected={value === mode ? 'true' : undefined}
          data-unavailable={unavailable ? 'true' : undefined}>
          <input type="radio" name={name} value={mode} checked={value === mode} disabled={unavailable}
            aria-labelledby={`${id}-title`} aria-describedby={`${id}-description`} onChange={() => onChange(mode)} />
          <span className="delivery-card-body">
            <strong id={`${id}-title`}>{choice.title}</strong>
            <span id={`${id}-description`}>{choice.description}{unavailable && <em> {pullRequestUnavailable}</em>}</span>
          </span>
        </label>
      })}
    </div>
  </fieldset>
}
