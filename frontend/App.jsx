import './App.css';
import ServiceBuilder from './components/ServiceBuilder';
import { useServiceBuilder } from './hooks/useServiceBuilder';

function App() {
  const builder = useServiceBuilder();

  return (
    <div className="app-shell">
      <aside className="sidebar">
        <a className="brand" href="#service-builder" aria-label="Service Builder home">
          <span className="brand-mark" aria-hidden="true">BCG</span>
          <span>AI<span className="brand-light">ChatBot</span></span>
        </a>

        <div className="sidebar-label">WORKSPACE</div>
        <div className="sidebar-item sidebar-item-active">
          <span className="sidebar-item-icon" aria-hidden="true">✳</span>
          <span>MV Service Builder</span>
        </div>

        <div className="sidebar-bottom">
          <span className="status-dot" aria-hidden="true" />
          <span>Draft workspace</span>
        </div>
      </aside>
      <ServiceBuilder builder={builder} />
    </div>
  );
}

export default App;
