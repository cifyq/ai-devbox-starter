import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import '@fontsource-variable/dm-sans/wght.css'
import { captureGitHubAppReturn } from '@/lib/github-source'
import App from './App'
import { captureGitHubConnectionReturn } from './GitHubConnectionSetup'
import { ThemeProvider } from './Theme'
import './styles.css'

const githubReturn = captureGitHubAppReturn()
const githubConnectionReturn = captureGitHubConnectionReturn()
createRoot(document.getElementById('root')!).render(<StrictMode><ThemeProvider>
  <App githubReturn={githubReturn} githubConnectionReturn={githubConnectionReturn} />
</ThemeProvider></StrictMode>)
