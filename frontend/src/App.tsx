import { BrowserRouter, Routes, Route, Navigate } from 'react-router-dom'
import { SessionProvider } from './components/SessionProvider'
import { Layout } from './components/Layout'
import { Home } from './pages/Home'
import { RecommendationView } from './pages/RecommendationView'
import { CapabilityView } from './pages/CapabilityView'
import { AuditView } from './pages/AuditView'
import { AgentView } from './pages/AgentView'
import { DemoView } from './pages/DemoView'

export function App() {
  return (
    <SessionProvider>
      <BrowserRouter>
        <Layout>
          <Routes>
            <Route path="/" element={<Home />} />
            <Route path="/recommendations/:recommendation_id/view" element={<RecommendationView />} />
            <Route path="/capabilities/view" element={<CapabilityView />} />
            <Route path="/audit/view" element={<AuditView />} />
            <Route path="/agent/view" element={<AgentView />} />
            <Route path="/demo/view" element={<DemoView />} />
            <Route path="*" element={<Navigate to="/" replace />} />
          </Routes>
        </Layout>
      </BrowserRouter>
    </SessionProvider>
  )
}
