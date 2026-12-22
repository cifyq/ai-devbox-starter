import { projectPath, request } from './api'
import type { Connection } from './api'
import { Feedback, Modal, useAction } from './ui'

export function RemoveConnectionDialog({ projectId, connection, onClose, onRemoved }: {
  projectId: string
  connection: Connection
  onClose: () => void
  onRemoved: () => void
}) {
  const action = useAction()

  return <Modal title="Bağlantıyı kaldır" onClose={onClose} canClose={!action.busy}>
    <p>{connection.authMode === 'github_app'
      ? `${connection.name} bağlantısının Studio’daki depo erişimi kaldırılır. Uygulamanın GitHub kurulumunu GitHub ayarlarından yönetebilirsiniz.`
      : `${connection.name} bağlantısına bağlı akışlar yeniden eşleme isteyebilir.`}</p>
    <Feedback error={action.error} />
    <button type="button" className="button danger" disabled={action.busy} onClick={() => void action.act(async () => {
      await request(projectPath(projectId, `/connections/${encodeURIComponent(connection.id)}`), 'DELETE')
      onRemoved()
    })}>Bağlantıyı kaldır</button>
  </Modal>
}
