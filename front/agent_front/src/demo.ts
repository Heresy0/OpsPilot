import './assets/main.css'

import { createApp } from 'vue'
import App from './App.vue'
import { createDemoFetcher, demoIncidentId, demoToken } from './demo-api'

createApp(App, {
  demo: { fetcher: createDemoFetcher(), token: demoToken, incidentId: demoIncidentId },
}).mount('#app')
