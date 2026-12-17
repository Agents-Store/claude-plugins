import type { CollectionConfig } from 'payload'

export const Users = {
  slug: 'users',
  fields: [{ name: 'email', type: 'email' }],
} satisfies CollectionConfig
