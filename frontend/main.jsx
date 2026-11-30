import { StrictMode } from 'react'
// Mount the React app into the browser root so the service builder can render immediately.
import { createRoot } from 'react-dom/client'
import './index.css'
import App from './App.jsx'

// Mount the service builder as the React application's root view.
createRoot(document.getElementById('root')).render(
  <StrictMode>
    <App />
  </StrictMode>,
)
