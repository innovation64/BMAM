import { useEffect, useState } from 'react';
import { AlertTriangle, CheckCircle2, Cpu, DatabaseBackup, KeyRound, ServerCog, ShieldCheck } from 'lucide-react';
import { apiFetch } from '../utils/apiClient';

const DIAGNOSTIC_LABELS = {
    BMAM2_RETRIEVAL_TRACE: 'Retrieval trace',
    BMAM2_PIN_EMBEDDING_CACHE: 'Embedding cache pin',
    BMAM2_PLASTICITY_STRICT: 'Plasticity strict',
};

export function OpsPage() {
    const [status, setStatus] = useState(null);
    const [error, setError] = useState(null);

    useEffect(() => {
        const fetchStatus = async () => {
            try {
                const resp = await apiFetch('/v1/system/productization');
                if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
                setStatus(await resp.json());
                setError(null);
            } catch (e) {
                setError(e.message || 'Failed to load productization status');
            }
        };
        fetchStatus();
    }, []);

    const diagnosticsOn = status
        ? Object.entries(status.diagnostics || {}).filter(([, enabled]) => enabled)
        : [];

    return (
        <div className="h-full overflow-y-auto p-6 space-y-5 scrollbar-thin">
            <div className="flex items-center justify-between gap-4">
                <div>
                    <h1 className="text-2xl font-bold text-foreground">Operations</h1>
                    <div className="text-xs text-white/50 font-mono">Private alpha readiness</div>
                </div>
                <StateBadge
                    ok={!!status?.auth?.protected && diagnosticsOn.length === 0}
                    label={diagnosticsOn.length === 0 ? 'Steady' : 'Diagnostics On'}
                />
            </div>

            {error && (
                <div className="border border-red-500/30 bg-red-500/10 text-red-300 rounded-lg px-4 py-3 text-sm">
                    {error}
                </div>
            )}

            {!status && !error && (
                <div className="text-sm text-muted animate-pulse">Loading operations status...</div>
            )}

            {status && (
                <>
                    <div className="grid grid-cols-1 md:grid-cols-4 gap-4">
                        <Metric
                            icon={<ShieldCheck size={17} />}
                            label="Stage"
                            value={status.stage.replace('_', ' ')}
                            good
                        />
                        <Metric
                            icon={<KeyRound size={17} />}
                            label="Auth"
                            value={status.auth.mode.replaceAll('_', ' ')}
                            good={status.auth.protected}
                        />
                        <Metric
                            icon={<DatabaseBackup size={17} />}
                            label="Scope"
                            value={status.current_scope}
                            good={status.storage.current_scope_exists}
                        />
                        <Metric
                            icon={<ServerCog size={17} />}
                            label="Diagnostics"
                            value={diagnosticsOn.length === 0 ? 'off' : `${diagnosticsOn.length} on`}
                            good={diagnosticsOn.length === 0}
                        />
                    </div>

                    <div className="grid grid-cols-1 xl:grid-cols-2 gap-5">
                        <section className="glass-panel p-4 space-y-4">
                            <SectionTitle icon={<KeyRound size={16} />} title="Access" />
                            <Row label="Protected" value={status.auth.protected ? 'yes' : 'no'} ok={status.auth.protected} />
                            <Row label="Scoped keys" value={status.auth.scoped_key_count.toString()} ok={status.auth.scoped_key_count > 0} />
                            <Row label="Rate limit" value={formatRateLimit(status.auth.rate_limit_per_minute)} ok={status.auth.rate_limit_per_minute > 0} />
                            <Row label="Current scope" value={status.current_scope} ok />
                        </section>

                        <section className="glass-panel p-4 space-y-4">
                            <SectionTitle icon={<DatabaseBackup size={16} />} title="Storage" />
                            <Row label="data/" value={status.storage.data_root_exists ? 'present' : 'missing'} ok={status.storage.data_root_exists} />
                            <Row label="backups/" value={status.storage.backups_root_exists ? 'present' : 'missing'} ok={status.storage.backups_root_exists} />
                            <Row label="scope data" value={status.storage.current_scope_exists ? 'present' : 'not created'} ok={status.storage.current_scope_exists} />
                        </section>
                    </div>

                    <section className="glass-panel p-4 space-y-4">
                        <SectionTitle icon={<Cpu size={16} />} title="Runtime" />
                        {status.runtime ? (
                            <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
                                <Row
                                    label="OpenAI key"
                                    value={status.runtime.openai_key_configured ? 'configured' : 'missing'}
                                    ok={status.runtime.openai_key_configured}
                                />
                                <Row
                                    label="LLM base URL"
                                    value={status.runtime.openai_base_url || '—'}
                                    ok={!!status.runtime.openai_base_url}
                                />
                                <Row
                                    label="Default model"
                                    value={status.runtime.default_model || '—'}
                                    ok={!!status.runtime.default_model}
                                />
                                <Row
                                    label="Embedding model"
                                    value={status.runtime.embedding_model || '—'}
                                    ok={!!status.runtime.embedding_model}
                                />
                                <Row
                                    label="Embedding cache"
                                    value={
                                        status.runtime.embedding_cache?.exists
                                            ? formatBytes(status.runtime.embedding_cache.bytes)
                                            : 'missing'
                                    }
                                    ok={!!status.runtime.embedding_cache?.exists}
                                />
                                <Row
                                    label="Cache path"
                                    value={status.runtime.embedding_cache?.path || '—'}
                                    ok={!!status.runtime.embedding_cache?.path}
                                />
                            </div>
                        ) : (
                            <div className="text-xs text-muted">runtime block unavailable</div>
                        )}
                    </section>

                    <section className="glass-panel p-4 space-y-4">
                        <SectionTitle icon={<ServerCog size={16} />} title="Deployment" />
                        <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
                            <PathPill label="UI" value={status.deployment.ui_path} />
                            <PathPill label="Compose" value={status.deployment.compose_file} />
                            <PathPill label="Backup" value={status.deployment.backup_script} />
                            <PathPill label="Runbook" value={status.deployment.runbook} />
                        </div>
                    </section>

                    <section className="glass-panel p-4 space-y-4">
                        <SectionTitle icon={<AlertTriangle size={16} />} title="Diagnostic Flags" />
                        <div className="grid grid-cols-1 md:grid-cols-3 gap-3">
                            {Object.entries(status.diagnostics || {}).map(([name, enabled]) => (
                                <div key={name} className="flex items-center justify-between border border-border rounded-lg px-3 py-2">
                                    <span className="text-sm text-secondary">{DIAGNOSTIC_LABELS[name] || name}</span>
                                    <StateBadge ok={!enabled} label={enabled ? 'on' : 'off'} />
                                </div>
                            ))}
                        </div>
                    </section>
                </>
            )}
        </div>
    );
}

function SectionTitle({ icon, title }) {
    return (
        <div className="flex items-center gap-2 text-sm font-semibold text-foreground">
            <span className="text-primary">{icon}</span>
            <span>{title}</span>
        </div>
    );
}

function Metric({ icon, label, value, good }) {
    return (
        <div className="glass-panel p-4 space-y-2">
            <div className="flex items-center justify-between">
                <span className="text-muted">{icon}</span>
                <StateDot ok={good} />
            </div>
            <div className="text-xs uppercase tracking-wider text-muted">{label}</div>
            <div className="text-sm font-semibold text-foreground truncate">{value}</div>
        </div>
    );
}

function Row({ label, value, ok }) {
    return (
        <div className="flex items-center justify-between gap-3 text-sm">
            <span className="text-secondary">{label}</span>
            <span className={`font-mono text-xs ${ok ? 'text-emerald-300' : 'text-amber-300'}`}>{value}</span>
        </div>
    );
}

function PathPill({ label, value }) {
    return (
        <div className="border border-border rounded-lg px-3 py-2">
            <div className="text-[10px] uppercase tracking-wider text-muted">{label}</div>
            <div className="text-xs font-mono text-secondary truncate">{value}</div>
        </div>
    );
}

function StateDot({ ok }) {
    return (
        <span className={`w-2 h-2 rounded-full ${ok ? 'bg-emerald-400' : 'bg-amber-400'}`} />
    );
}

function StateBadge({ ok, label }) {
    return (
        <span className={`inline-flex items-center gap-1.5 rounded-full border px-2 py-1 text-xs ${
            ok
                ? 'border-emerald-500/30 bg-emerald-500/10 text-emerald-300'
                : 'border-amber-500/30 bg-amber-500/10 text-amber-300'
        }`}>
            {ok ? <CheckCircle2 size={13} /> : <AlertTriangle size={13} />}
            {label}
        </span>
    );
}

function formatRateLimit(value) {
    return value > 0 ? `${value}/min` : 'off';
}

function formatBytes(n) {
    if (n == null || isNaN(n)) return '—';
    if (n < 1024) return `${n} B`;
    if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
    if (n < 1024 * 1024 * 1024) return `${(n / 1024 / 1024).toFixed(1)} MB`;
    return `${(n / 1024 / 1024 / 1024).toFixed(2)} GB`;
}
