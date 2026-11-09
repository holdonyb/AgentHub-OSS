import React from 'react';
import ReactDOM from 'react-dom/client';
import App from './App';
import { captureInviteToken, InviteAccept } from './InviteAccept';
import './tokens.css';
import './styles.css';
import './workspace.css';

const inviteRoute = window.location.pathname.replace(/\/$/, '') === '/invite';
const inviteToken = inviteRoute ? captureInviteToken() : null;

ReactDOM.createRoot(document.getElementById('root')!).render(
  <React.StrictMode>
    {inviteRoute ? <InviteAccept token={inviteToken} /> : <App />}
  </React.StrictMode>,
);
