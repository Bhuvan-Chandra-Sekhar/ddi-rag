import { useEffect, useRef } from 'react';
import Header from './components/Header.jsx';
import Footer from './components/Footer.jsx';
import DustField from './components/DustField.jsx';
import InlineAlert from './components/InlineAlert.jsx';
import Home from './screens/Home.jsx';
import Checker from './screens/Checker.jsx';
import Scanning from './screens/Scanning.jsx';
import Results from './screens/Results.jsx';
import Auth from './screens/Auth.jsx';
import Dashboard from './screens/Dashboard.jsx';
import { token } from './api.js';
import { AppStateProvider, useAppState } from './state/AppStateContext.jsx';

// Top-level router. State ownership lives in AppStateContext — this
// component only reads it and renders the view it points to.
function AppShell() {
  const {
    view, user, draft, setDraft, resultsData, scanError,
    nav, handleSubmitCheck, handleScanDone, handleScanError,
    handleSignOut, handleAuthenticated, handleStartOver, handleCheckAnother,
  } = useAppState();

  // This is a single-page app, so changing view never reloads the page and
  // the browser does not move focus. The button that was just clicked is
  // removed from the page and focus falls back to <body>, which leaves a
  // keyboard or screen-reader user at the top with no sign anything
  // happened. Move focus to the new view's heading (or its <main>) instead.
  const firstRender = useRef(true);
  useEffect(() => {
    if (firstRender.current) {
      firstRender.current = false;
      return;
    }
    const target = document.querySelector('main h1') || document.querySelector('main');
    if (!target) return;
    if (!target.hasAttribute('tabindex')) target.setAttribute('tabindex', '-1');
    target.focus({ preventScroll: true });
  }, [view]);

  return (
    <div className="min-h-screen flex flex-col">
      {view !== 'home' && <DustField />}
      <Header view={view} user={user} onNav={nav} onSignOut={handleSignOut} />

      {/* Not while a check is running: leaving then would look like cancelling it. */}
      {view !== 'home' && view !== 'scanning' && (
        <div className="back-row w-full mx-auto px-6">
          <button onClick={() => nav('home')} className="text-[13px] font-semibold underline underline-link py-1" style={{ color: 'var(--primary)' }}>
            ← Back to home
          </button>
        </div>
      )}

      {view === 'home' && <Home user={user} onNav={nav} />}

      {view === 'checker' && (
        <>
          {scanError && (
            <div className="max-w-3xl mx-auto px-6 pt-6 -mb-4">
              <InlineAlert>{scanError}</InlineAlert>
            </div>
          )}
          <Checker draft={draft} setDraft={setDraft} onSubmit={handleSubmitCheck} />
        </>
      )}

      {view === 'scanning' && (
        <Scanning
          medications={[...(draft.checking ? [draft.checking] : []), ...draft.current]}
          allergies={draft.allergies}
          onDone={handleScanDone}
          onError={handleScanError}
        />
      )}

      {view === 'results' && resultsData && (
        <Results
          data={resultsData.data}
          checkingCount={resultsData.checkingCount}
          draft={draft}
          onNewCheck={handleStartOver}
          onCheckAnother={handleCheckAnother}
        />
      )}

      {view === 'auth' && <Auth onAuthenticated={handleAuthenticated} onSkip={() => nav('checker')} />}
      {view === 'clinician' && <Auth mode="clinician" onAuthenticated={() => { window.location.href = '/clinical'; }} onSkip={() => nav('checker')} />}

      {view === 'dashboard' && (
        token() ? (
          <Dashboard onSessionExpired={handleSignOut} />
        ) : (
          <Auth onAuthenticated={handleAuthenticated} onSkip={() => nav('checker')} />
        )
      )}

      <Footer />
    </div>
  );
}

export default function App() {
  return (
    <AppStateProvider>
      <AppShell />
    </AppStateProvider>
  );
}
