import { defineEndpoint } from '@directus/extensions-sdk'

export default defineEndpoint((router) => {
  router.get('/ping', (_req, res) => res.send('pong'))
  router.post('/points', (_req, res) => res.send('ok'))
})
