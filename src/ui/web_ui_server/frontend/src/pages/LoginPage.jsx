import { useState } from 'react';
import { useNavigate, useLocation } from 'react-router-dom';
import { setStoredApiKey } from '../utils/apiClient';
import { LogIn, KeyRound, User as UserIcon, Eye, EyeOff, Shield } from 'lucide-react';

export function LoginPage() {
  const navigate = useNavigate();
  const location = useLocation();
  const from = location.state?.from || '/';

  const [mode, setMode] = useState('user');         // 'user' | 'operator'
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [apiKey, setApiKey] = useState('');
  const [showPassword, setShowPassword] = useState(false);
  const [error, setError] = useState('');
  const [pending, setPending] = useState(false);

  const submit = async (e) => {
    e.preventDefault();
    setError('');
    setPending(true);
    try {
      if (mode === 'user') {
        if (!username.trim() || !password) {
          setError('用户名和密码不能为空');
          return;
        }
        const res = await fetch('/v1/auth/login', {
          method:  'POST',
          headers: { 'Content-Type': 'application/json' },
          body:    JSON.stringify({
            username: username.trim(),
            password,
          }),
        });
        if (!res.ok) {
          let detail = '登录失败';
          try { detail = (await res.json()).detail || detail; } catch {}
          setError(detail);
          return;
        }
        const data = await res.json();
        setStoredApiKey(data.access_token);
        navigate(from, { replace: true });
      } else {
        // Operator mode — verify the API key via /v1/auth/me
        // before storing it. Avoids persisting a junk key.
        if (!apiKey.trim()) {
          setError('请输入 Operator API key');
          return;
        }
        const res = await fetch('/v1/auth/me', {
          headers: { 'X-API-Key': apiKey.trim() },
        });
        if (!res.ok) {
          let detail = 'Operator key 验证失败';
          try { detail = (await res.json()).detail || detail; } catch {}
          setError(detail);
          return;
        }
        const data = await res.json();
        if (data.role !== 'operator') {
          setError('此 API key 不具备 operator 权限');
          return;
        }
        setStoredApiKey(apiKey.trim());
        navigate('/admin', { replace: true });
      }
    } catch (err) {
      setError(`网络错误: ${err.message}`);
    } finally {
      setPending(false);
    }
  };

  return (
    <div className="flex h-screen w-screen items-center justify-center bg-background text-foreground p-4">
      <div className="w-full max-w-sm rounded-2xl border border-border bg-surface/60 backdrop-blur-md p-8 shadow-2xl">
        <div className="flex flex-col items-center mb-6">
          <div className="p-3 rounded-full bg-accent/10 mb-3">
            <LogIn size={22} className="text-accent" />
          </div>
          <h1 className="text-lg font-semibold tracking-wide">
            BMAM Memory
          </h1>
          <p className="text-xs text-muted mt-1">
            Sign in to your long-term memory
          </p>
        </div>

        <div className="flex rounded-lg bg-background/40 border border-border p-1 mb-5">
          <button
            type="button"
            onClick={() => { setMode('user'); setError(''); }}
            className={`flex-1 text-xs py-1.5 rounded-md transition-colors ${
              mode === 'user' ? 'bg-accent/20 text-foreground' : 'text-muted hover:text-foreground'
            }`}
          >
            User
          </button>
          <button
            type="button"
            onClick={() => { setMode('operator'); setError(''); }}
            className={`flex-1 text-xs py-1.5 rounded-md transition-colors flex items-center justify-center gap-1 ${
              mode === 'operator' ? 'bg-accent/20 text-foreground' : 'text-muted hover:text-foreground'
            }`}
          >
            <Shield size={11} />
            Operator
          </button>
        </div>

        <form onSubmit={submit} className="space-y-4">
          {mode === 'user' ? (
            <>
              <label className="block">
                <span className="block text-[10px] uppercase tracking-wider text-muted mb-1.5">
                  Username
                </span>
                <div className="flex items-center gap-2 border border-border rounded-lg bg-background/40 px-3 py-2 focus-within:border-accent transition-colors">
                  <UserIcon size={14} className="text-muted shrink-0" />
                  <input
                    type="text"
                    autoComplete="username"
                    value={username}
                    onChange={(e) => setUsername(e.target.value)}
                    disabled={pending}
                    className="flex-1 bg-transparent outline-none text-sm placeholder:text-muted/50"
                    placeholder="your-handle"
                  />
                </div>
              </label>

              <label className="block">
                <span className="block text-[10px] uppercase tracking-wider text-muted mb-1.5">
                  Password
                </span>
                <div className="flex items-center gap-2 border border-border rounded-lg bg-background/40 px-3 py-2 focus-within:border-accent transition-colors">
                  <KeyRound size={14} className="text-muted shrink-0" />
                  <input
                    type={showPassword ? 'text' : 'password'}
                    autoComplete="current-password"
                    value={password}
                    onChange={(e) => setPassword(e.target.value)}
                    disabled={pending}
                    className="flex-1 bg-transparent outline-none text-sm placeholder:text-muted/50"
                    placeholder="••••••••"
                  />
                  <button
                    type="button"
                    onClick={() => setShowPassword((v) => !v)}
                    className="text-muted hover:text-foreground transition-colors"
                    title={showPassword ? 'Hide' : 'Show'}
                  >
                    {showPassword ? <EyeOff size={14} /> : <Eye size={14} />}
                  </button>
                </div>
              </label>
            </>
          ) : (
            <label className="block">
              <span className="block text-[10px] uppercase tracking-wider text-muted mb-1.5">
                Operator API key
              </span>
              <div className="flex items-center gap-2 border border-border rounded-lg bg-background/40 px-3 py-2 focus-within:border-accent transition-colors">
                <Shield size={14} className="text-muted shrink-0" />
                <input
                  type={showPassword ? 'text' : 'password'}
                  value={apiKey}
                  onChange={(e) => setApiKey(e.target.value)}
                  disabled={pending}
                  className="flex-1 bg-transparent outline-none text-sm font-mono placeholder:text-muted/50"
                  placeholder="64-char hex"
                />
                <button
                  type="button"
                  onClick={() => setShowPassword((v) => !v)}
                  className="text-muted hover:text-foreground transition-colors"
                  title={showPassword ? 'Hide' : 'Show'}
                >
                  {showPassword ? <EyeOff size={14} /> : <Eye size={14} />}
                </button>
              </div>
            </label>
          )}

          {error && (
            <div className="text-xs text-red-400 bg-red-500/10 border border-red-500/30 rounded-lg px-3 py-2">
              {error}
            </div>
          )}

          <button
            type="submit"
            disabled={pending}
            className="w-full rounded-lg bg-accent text-background font-medium text-sm py-2 hover:bg-accent/90 transition-colors disabled:opacity-50 disabled:cursor-not-allowed"
          >
            {pending ? 'Signing in…' : (mode === 'user' ? 'Sign in' : 'Enter Admin')}
          </button>
        </form>

        <p className="text-[11px] text-muted/70 mt-6 text-center leading-relaxed">
          Public signup is closed. Accounts are provisioned by the
          operator.
        </p>
      </div>
    </div>
  );
}
