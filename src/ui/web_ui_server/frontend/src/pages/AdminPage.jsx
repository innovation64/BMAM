import { useEffect, useState, useCallback } from 'react';
import { useNavigate } from 'react-router-dom';
import {
  apiFetch, getStoredApiKey, setStoredApiKey,
} from '../utils/apiClient';
import {
  Shield, UserPlus, Trash2, LogOut, RefreshCw, X, Eye, EyeOff, Check,
} from 'lucide-react';

export function AdminPage() {
  const navigate = useNavigate();
  const [accounts, setAccounts] = useState([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [createOpen, setCreateOpen] = useState(false);
  const [authorized, setAuthorized] = useState(null);  // null=checking

  // 1. Verify the stored credential is operator role; else
  //    redirect home (covers a logged-in user typing /admin
  //    directly into the URL bar).
  useEffect(() => {
    let cancelled = false;
    (async () => {
      try {
        const res = await apiFetch('/v1/auth/me');
        if (cancelled) return;
        if (!res.ok) {
          setStoredApiKey('');
          navigate('/login', { replace: true });
          return;
        }
        const data = await res.json();
        if (data.role !== 'operator') {
          navigate('/', { replace: true });
          return;
        }
        setAuthorized(true);
      } catch (err) {
        if (!cancelled) setError(`认证失败: ${err.message}`);
      }
    })();
    return () => { cancelled = true; };
  }, [navigate]);

  const refresh = useCallback(async () => {
    setLoading(true);
    setError('');
    try {
      const res = await apiFetch('/v1/auth/admin/accounts');
      if (!res.ok) {
        let detail = '加载失败';
        try { detail = (await res.json()).detail || detail; } catch {}
        setError(detail);
        return;
      }
      const data = await res.json();
      setAccounts(data.accounts || []);
    } catch (err) {
      setError(`网络错误: ${err.message}`);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    if (authorized) refresh();
  }, [authorized, refresh]);

  const handleDelete = async (username) => {
    if (!confirm(`确定删除账号 "${username}" ？`)) return;
    try {
      const res = await apiFetch(
        `/v1/auth/admin/accounts/${encodeURIComponent(username)}`,
        { method: 'DELETE' },
      );
      if (!res.ok) {
        let detail = '删除失败';
        try { detail = (await res.json()).detail || detail; } catch {}
        setError(detail);
        return;
      }
      refresh();
    } catch (err) {
      setError(`网络错误: ${err.message}`);
    }
  };

  const handleLogout = () => {
    setStoredApiKey('');
    navigate('/login', { replace: true });
  };

  if (authorized === null) {
    return (
      <div className="flex h-screen items-center justify-center bg-background text-muted text-sm">
        Verifying operator credentials…
      </div>
    );
  }

  return (
    <div className="flex h-screen w-screen bg-background text-foreground">
      <div className="flex-1 flex flex-col max-w-4xl mx-auto w-full p-6 overflow-hidden">
        {/* Header */}
        <div className="flex items-center justify-between mb-6">
          <div className="flex items-center gap-3">
            <div className="p-2 rounded-lg bg-accent/10">
              <Shield size={18} className="text-accent" />
            </div>
            <div>
              <h1 className="text-lg font-semibold">Admin Console</h1>
              <p className="text-xs text-muted">
                Operator-only · manage user accounts
              </p>
            </div>
          </div>
          <div className="flex items-center gap-2">
            <button
              onClick={refresh}
              disabled={loading}
              className="p-2 text-muted hover:text-foreground border border-border rounded-lg hover:bg-surface transition-colors"
              title="Refresh"
            >
              <RefreshCw size={14} className={loading ? 'animate-spin' : ''} />
            </button>
            <button
              onClick={() => setCreateOpen(true)}
              className="flex items-center gap-1.5 px-3 py-2 bg-accent text-background text-sm rounded-lg hover:bg-accent/90 transition-colors"
            >
              <UserPlus size={14} />
              <span>New account</span>
            </button>
            <button
              onClick={handleLogout}
              className="flex items-center gap-1.5 px-3 py-2 text-sm text-red-300 hover:text-red-200 border border-red-500/30 hover:bg-red-500/10 rounded-lg transition-colors"
            >
              <LogOut size={14} />
              <span>Sign out</span>
            </button>
          </div>
        </div>

        {error && (
          <div className="text-xs text-red-400 bg-red-500/10 border border-red-500/30 rounded-lg px-3 py-2 mb-4">
            {error}
          </div>
        )}

        {/* Accounts table */}
        <div className="flex-1 overflow-auto rounded-xl border border-border bg-surface/40">
          <table className="w-full text-sm">
            <thead className="bg-surface/60 sticky top-0">
              <tr className="text-left text-[10px] uppercase tracking-wider text-muted">
                <th className="px-4 py-2.5">Username</th>
                <th className="px-4 py-2.5">Created</th>
                <th className="px-4 py-2.5">Last login</th>
                <th className="px-4 py-2.5 text-right">Actions</th>
              </tr>
            </thead>
            <tbody>
              {accounts.length === 0 && !loading && (
                <tr>
                  <td colSpan={4} className="px-4 py-10 text-center text-muted text-xs italic">
                    No accounts yet. Click "New account" to create the first one.
                  </td>
                </tr>
              )}
              {accounts.map((a) => (
                <tr key={a.username} className="border-t border-border/50 hover:bg-surface/30">
                  <td className="px-4 py-2.5 font-medium">{a.username}</td>
                  <td className="px-4 py-2.5 text-muted text-xs font-mono">
                    {a.created_at || '—'}
                  </td>
                  <td className="px-4 py-2.5 text-muted text-xs font-mono">
                    {a.last_login_at || 'never'}
                  </td>
                  <td className="px-4 py-2.5 text-right">
                    <button
                      onClick={() => handleDelete(a.username)}
                      className="p-1.5 text-red-300 hover:text-red-200 hover:bg-red-500/10 rounded transition-colors"
                      title="Delete account"
                    >
                      <Trash2 size={14} />
                    </button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </div>

      {createOpen && (
        <CreateAccountModal
          onClose={() => setCreateOpen(false)}
          onCreated={() => { setCreateOpen(false); refresh(); }}
          onError={setError}
        />
      )}
    </div>
  );
}

function CreateAccountModal({ onClose, onCreated, onError }) {
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [showPassword, setShowPassword] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [localError, setLocalError] = useState('');

  const submit = async (e) => {
    e.preventDefault();
    setLocalError('');
    setSubmitting(true);
    try {
      const res = await apiFetch('/v1/auth/admin/accounts', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          username: username.trim(),
          password,
        }),
      });
      if (!res.ok) {
        let detail = '创建失败';
        try { detail = (await res.json()).detail || detail; } catch {}
        setLocalError(detail);
        return;
      }
      onCreated();
    } catch (err) {
      setLocalError(`网络错误: ${err.message}`);
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div className="fixed inset-0 z-50 bg-black/60 flex items-center justify-center p-4">
      <div className="w-full max-w-sm rounded-2xl border border-border bg-surface p-6">
        <div className="flex items-center justify-between mb-4">
          <h2 className="text-sm font-semibold">Create account</h2>
          <button
            onClick={onClose}
            className="text-muted hover:text-foreground"
          >
            <X size={16} />
          </button>
        </div>

        <form onSubmit={submit} className="space-y-3">
          <label className="block">
            <span className="block text-[10px] uppercase tracking-wider text-muted mb-1.5">
              Username
            </span>
            <input
              autoFocus
              value={username}
              onChange={(e) => setUsername(e.target.value)}
              disabled={submitting}
              placeholder="lowercase a-z 0-9 _"
              className="w-full bg-background/40 border border-border rounded-lg px-3 py-2 text-sm outline-none focus:border-accent transition-colors"
            />
            <span className="text-[10px] text-muted/70">
              3-32 chars, ^[a-z0-9_]+$
            </span>
          </label>

          <label className="block">
            <span className="block text-[10px] uppercase tracking-wider text-muted mb-1.5">
              Password
            </span>
            <div className="flex items-center gap-2 border border-border rounded-lg bg-background/40 px-3 py-2 focus-within:border-accent transition-colors">
              <input
                type={showPassword ? 'text' : 'password'}
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                disabled={submitting}
                placeholder="••••••••"
                className="flex-1 bg-transparent outline-none text-sm"
              />
              <button
                type="button"
                onClick={() => setShowPassword((v) => !v)}
                className="text-muted hover:text-foreground"
                title={showPassword ? 'Hide' : 'Show'}
              >
                {showPassword ? <EyeOff size={14} /> : <Eye size={14} />}
              </button>
            </div>
            <span className="text-[10px] text-muted/70">
              8-128 chars
            </span>
          </label>

          {localError && (
            <div className="text-xs text-red-400 bg-red-500/10 border border-red-500/30 rounded-lg px-3 py-2">
              {localError}
            </div>
          )}

          <div className="flex gap-2 pt-2">
            <button
              type="button"
              onClick={onClose}
              disabled={submitting}
              className="flex-1 px-3 py-2 rounded-lg text-sm text-muted border border-border hover:text-foreground transition-colors"
            >
              Cancel
            </button>
            <button
              type="submit"
              disabled={submitting}
              className="flex-1 flex items-center justify-center gap-1.5 px-3 py-2 rounded-lg text-sm bg-accent text-background hover:bg-accent/90 transition-colors disabled:opacity-50"
            >
              <Check size={14} />
              {submitting ? 'Creating…' : 'Create'}
            </button>
          </div>
        </form>
      </div>
    </div>
  );
}
