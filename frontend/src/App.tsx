import { BrowserRouter, Route, Routes } from "react-router-dom"
import { Toaster } from "sonner"
import { AppLayout } from "@/components/layout/app-layout"
import { LoginPage } from "@/components/login-page"
import { HelpPage } from "@/pages/help"
import { PrecheckPage } from "@/pages/precheck"
import { ProtocolCheckPage } from "@/pages/protocols"
import { SchedulerPage } from "@/pages/scheduler"
import { AuthProvider, useAuth } from "@/state/auth"
import { HealthProvider } from "@/state/health"

function Gate() {
  const { authed } = useAuth()
  if (!authed) return <LoginPage />
  return (
    <HealthProvider>
      <AppLayout />
    </HealthProvider>
  )
}

export default function App() {
  return (
    <AuthProvider>
      <BrowserRouter>
        <Routes>
          <Route element={<Gate />}>
            <Route index element={<ProtocolCheckPage />} />
            <Route path="scheduler" element={<SchedulerPage />} />
            <Route path="precheck" element={<PrecheckPage />} />
            <Route path="help" element={<HelpPage />} />
          </Route>
        </Routes>
      </BrowserRouter>
      <Toaster position="top-right" theme="dark" richColors />
    </AuthProvider>
  )
}
