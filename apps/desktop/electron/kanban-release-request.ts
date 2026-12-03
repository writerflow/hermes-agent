interface KanbanReleaseApiRequest {
  path: string
  method?: string
  upload?: unknown
  connectionId?: string | null
  profile?: string | null
  kanbanReleaseScope?: {
    serverInstallId: string
    boardInstance?: string
  }
}

const releasePath = /^\/api\/plugins\/kanban\/tasks\/[\w-]+\/triage-release(?:\/([0-9a-f-]+)(\/acknowledge)?)?$/
const installId = /^[0-9a-f]{32}$/
const uuid = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/

function validOwner(request: KanbanReleaseApiRequest): boolean {
  return Boolean(request.connectionId?.trim() && request.profile?.trim() && request.profile !== 'all')
}

function validBoardQuery(query: string): boolean {
  const params = new URLSearchParams(query)
  const boards = params.getAll('board')

  return (
    boards.length === 1 &&
    /^[a-z0-9][a-z0-9_-]{0,63}$/.test(boards[0]) &&
    [...params.keys()].every(key => key === 'board')
  )
}

function validReleasePins(
  scope: NonNullable<KanbanReleaseApiRequest['kanbanReleaseScope']>,
  initialView: boolean
): boolean {
  return (
    installId.test(scope.serverInstallId) &&
    Object.keys(scope).every(key => key === 'serverInstallId' || key === 'boardInstance') &&
    (scope.boardInstance == null ? initialView : uuid.test(scope.boardInstance))
  )
}

export function validateKanbanReleaseRequest(request: KanbanReleaseApiRequest) {
  const [path, query = ''] = String(request?.path ?? '').split('?')
  const match = releasePath.exec(path)
  const scope = request?.kanbanReleaseScope

  if (!match && !scope) {
    return
  }

  const method = (request.method ?? 'GET').toUpperCase()
  const initialView = method === 'GET' && !match?.[1]
  const validMethod = match?.[1] ? (match[2] ? method === 'POST' : method === 'GET') : ['GET', 'POST'].includes(method)

  if (
    !match ||
    !scope ||
    !validMethod ||
    request.path.includes('#') ||
    request.upload ||
    !validOwner(request) ||
    !validReleasePins(scope, initialView) ||
    !validBoardQuery(query)
  ) {
    throw new Error('Invalid Dashboard Triage release request scope')
  }
}

export async function pinKanbanReleasePath(
  request: KanbanReleaseApiRequest,
  routedPath: string,
  readStatus: () => Promise<unknown>
): Promise<string> {
  const scope = request.kanbanReleaseScope

  if (!scope) {
    return routedPath
  }

  const status = (await readStatus()) as { install_id?: unknown } | null

  if (!status || status.install_id !== scope.serverInstallId) {
    throw new Error('The original Dashboard server could not be verified')
  }

  const [path, query = ''] = routedPath.split('?')
  const params = new URLSearchParams(query)
  params.set('expected_server_install_id', scope.serverInstallId)

  if (scope.boardInstance) {
    params.set('expected_board_instance', scope.boardInstance)
  }

  return `${path}?${params}`
}

export async function dispatchRegistryApiTransport<Connection, Result>(
  request: KanbanReleaseApiRequest,
  resolve: () => Promise<Connection>,
  route: (connection: Connection) => string,
  readStatus: (connection: Connection) => Promise<unknown>,
  dispatch: (connection: Connection, path: string) => Promise<Result>
): Promise<{ connection: Connection; requestPath: string; response: Result }> {
  const connection = await resolve()
  const requestPath = await pinKanbanReleasePath(request, route(connection), () => readStatus(connection))
  const response = await dispatch(connection, requestPath)

  return { connection, requestPath, response }
}
