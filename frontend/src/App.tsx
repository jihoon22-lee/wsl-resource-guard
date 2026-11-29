import { useEffect } from 'preact/hooks';
import { Layout } from './components/Layout';
import { currentRoute, initRouter } from './router';
import { initBootstrap, initTheme, refreshCore, startLiveUpdates } from './store';
import { ActionDetailView, IncidentDetailView, TargetDetailView } from './views/InvestigateViews';
import { OverviewView } from './views/OverviewView';
import { ServicesView } from './views/ServicesView';
import { SettingsView } from './views/SettingsView';
import { StorageView } from './views/StorageView';
import { TimelineView } from './views/TimelineView';
import { WorkloadsView } from './views/WorkloadsView';

export function App() {
  useEffect(() => {
    initTheme();
    const stopRouter = initRouter();
    let stopLive: (() => void) | null = null;
    void (async () => {
      await initBootstrap();
      await refreshCore(false);
      stopLive = startLiveUpdates();
    })();
    return () => {
      stopRouter();
      if (stopLive) stopLive();
    };
  }, []);

  const name = currentRoute.value.name;

  return (
    <Layout>
      {name === 'overview' && <OverviewView />}
      {name === 'workloads' && <WorkloadsView />}
      {name === 'services' && <ServicesView />}
      {name === 'storage' && <StorageView />}
      {name === 'timeline' && <TimelineView />}
      {name === 'settings' && <SettingsView />}
      {name === 'incident' && <IncidentDetailView />}
      {name === 'target' && <TargetDetailView />}
      {name === 'action' && <ActionDetailView />}
    </Layout>
  );
}
