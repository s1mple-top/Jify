/// <reference types="vite/client" />

interface JifyBootstrap {
  baseUrl: string
  token: string
  platform: NodeJS.Platform
}

interface Window {
  jify?: { bootstrap: () => Promise<JifyBootstrap> }
}
