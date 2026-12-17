import { describe, expect, it } from 'vitest'
import { apiBaseUrl } from './api'

describe('apiBaseUrl', () => {
  it('uses the Vite proxy when unset and strips trailing slashes', () => {
    expect(apiBaseUrl(undefined)).toBe('/api')
    expect(apiBaseUrl('')).toBe('/api')
    expect(apiBaseUrl('   ')).toBe('/api')
    expect(apiBaseUrl('https://api.example.com/')).toBe(
      'https://api.example.com',
    )
    expect(apiBaseUrl('https://api.example.com///')).toBe(
      'https://api.example.com',
    )
  })
})
