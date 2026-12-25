import { buildConfig } from 'payload'

export default buildConfig({
  collections: [{ slug: 'orders', fields: [{ name: 'total', type: 'number' }] }],
  globals: [{ slug: 'footer', fields: [{ name: 'note', type: 'text' }] }],
})
