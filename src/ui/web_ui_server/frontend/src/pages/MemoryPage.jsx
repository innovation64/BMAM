import { useState, useEffect, useCallback } from 'react';
import { motion, AnimatePresence } from 'framer-motion';
import { Search, Plus, Trash2, Edit3, X, ChevronLeft, ChevronRight, LayoutGrid, List, Brain, AlertTriangle } from 'lucide-react';
import { apiFetch } from '../utils/apiClient';

const MEMORY_TYPES = ['all', 'episodic', 'semantic', 'procedural', 'working'];
const BRAIN_REGIONS = ['all', 'hippocampus', 'temporal_lobe', 'amygdala', 'prefrontal', 'basal_ganglia'];

// Layered taxonomy from the greeting fast-path + interaction-recall
// design. Stored on memory.metadata.type by the coordinator's
// store_memory_if_needed path. 'conversation' is the legacy default
// before the layer split landed.
const MEMORY_LAYERS = ['all', 'interaction', 'fact', 'preference', 'conversation'];

const LAYER_BADGE = {
    interaction: { label: 'interaction', tone: 'bg-cyan-500/15 text-cyan-300 border-cyan-500/30' },
    fact:        { label: 'fact',        tone: 'bg-emerald-500/15 text-emerald-300 border-emerald-500/30' },
    preference:  { label: 'preference',  tone: 'bg-violet-500/15 text-violet-300 border-violet-500/30' },
    conversation:{ label: 'conversation',tone: 'bg-white/5 text-white/60 border-white/10' },
};

export function MemoryPage() {
    // Tab gate. 'stored' = legacy DB list (existing behavior).
    // 'events' = event-backed list from /v1/memories/events. Search,
    // edit, soft-delete, and hard-delete affordances are stored-only;
    // event rows are read-only in v1.
    const [tab, setTab] = useState('stored');
    const [memories, setMemories] = useState([]);
    const [total, setTotal] = useState(0);
    const [eventMemories, setEventMemories] = useState([]);
    const [eventTotal, setEventTotal] = useState(0);
    const [page, setPage] = useState(1);
    const [pageSize] = useState(20);
    const [loading, setLoading] = useState(false);
    const [searchQuery, setSearchQuery] = useState('');
    const [searchResults, setSearchResults] = useState(null);
    const [typeFilter, setTypeFilter] = useState('all');
    const [regionFilter, setRegionFilter] = useState('all');
    const [layerFilter, setLayerFilter] = useState('all');
    const [viewMode, setViewMode] = useState('card');
    const [editingMemory, setEditingMemory] = useState(null);
    const [showAddModal, setShowAddModal] = useState(false);
    const [showDeleteConfirm, setShowDeleteConfirm] = useState(null);
    const [showHardDeleteModal, setShowHardDeleteModal] = useState(null);
    const [error, setError] = useState(null);
    // Caller's role + the hard-delete env gate, read once on
    // mount from /v1/system/whoami. The whoami endpoint is the
    // role-discovery surface accessible to viewer/member/owner/
    // operator (productization is owner+operator only).
    //   role=null while loading; if the fetch fails we stay
    //   in a least-privilege view (no destructive affordances).
    const [role, setRole] = useState(null);
    const [hardDeleteApiEnabled, setHardDeleteApiEnabled] = useState(false);

    useEffect(() => {
        const fetchWhoami = async () => {
            try {
                const resp = await apiFetch('/v1/system/whoami');
                if (!resp.ok) return;
                const data = await resp.json();
                setRole(data?.role ?? null);
                setHardDeleteApiEnabled(
                    Boolean(data?.hard_delete_api_enabled)
                );
            } catch {
                // role stays null on any error — UI defaults to
                // least privilege (no write/delete affordances).
            }
        };
        fetchWhoami();
    }, []);

    // Derived permissions. Server still enforces every boundary;
    // these flags exist only to gate UI affordances so the
    // operator never sees buttons that 403 anyway.
    const canWrite      = role === 'member' || role === 'owner';
    const canSoftDelete = role === 'member' || role === 'owner';
    const canHardDelete = role === 'owner' && hardDeleteApiEnabled;
    const isOperator    = role === 'operator';
    // Back-compat alias for MemoryCard / MemoryRow which take a
    // `hardDeleteEnabled` prop. Pass the role-aware computed
    // value rather than the raw env flag so non-owner UIs don't
    // even see the affordance.
    const hardDeleteEnabled = canHardDelete;

    // Reset to page 1 when filters change
    useEffect(() => { setPage(1); }, [typeFilter, regionFilter, layerFilter]);

    const fetchMemories = useCallback(async () => {
        setLoading(true);
        try {
            const resp = await apiFetch(`/v1/memories/?page=${page}&page_size=${pageSize}`);
            const data = await resp.json();
            let items = data.memories || [];
            // Client-side filtering
            if (typeFilter !== 'all') {
                items = items.filter(m => m.memory_type === typeFilter);
            }
            if (regionFilter !== 'all') {
                items = items.filter(m => m.brain_region === regionFilter);
            }
            if (layerFilter !== 'all') {
                items = items.filter(m => (m.metadata?.type ?? 'conversation') === layerFilter);
            }
            setMemories(items);
            setTotal(data.total || 0);
        } catch (e) {
            console.error('Failed to fetch memories:', e);
            setError('Failed to load memories');
        }
        setLoading(false);
    }, [page, pageSize, typeFilter, regionFilter, layerFilter]);

    useEffect(() => {
        if (tab === 'stored' && !searchResults) {
            fetchMemories();
        }
    }, [tab, fetchMemories, searchResults]);

    const fetchEventMemories = useCallback(async () => {
        setLoading(true);
        try {
            const offset = (page - 1) * pageSize;
            const resp = await apiFetch(
                `/v1/memories/events?limit=${pageSize}&offset=${offset}`
            );
            const data = await resp.json();
            let items = data.memories || [];
            // Same client-side filter pipeline as Stored. Events
            // tab uses metadata.type ?? 'conversation' for the
            // layer chip, so the layer filter is the most useful;
            // type/region filters mostly pass-through (events are
            // all episodic / hippocampus today).
            if (typeFilter !== 'all') {
                items = items.filter(m => m.memory_type === typeFilter);
            }
            if (regionFilter !== 'all') {
                items = items.filter(m => m.brain_region === regionFilter);
            }
            if (layerFilter !== 'all') {
                items = items.filter(m => (m.metadata?.type ?? 'conversation') === layerFilter);
            }
            setEventMemories(items);
            setEventTotal(data.total || 0);
        } catch (e) {
            console.error('Failed to fetch event memories:', e);
            setError('Failed to load event memories');
        }
        setLoading(false);
    }, [page, pageSize, typeFilter, regionFilter, layerFilter]);

    useEffect(() => {
        if (tab === 'events') {
            fetchEventMemories();
        }
    }, [tab, fetchEventMemories]);

    // Switch tabs cleanly: reset pagination, clear any stored
    // search results so they don't bleed into the events list,
    // and clear transient errors.
    const switchTab = (next) => {
        if (next === tab) return;
        setTab(next);
        setPage(1);
        setSearchQuery('');
        setSearchResults(null);
        setError(null);
    };

    const handleSearch = async () => {
        if (!searchQuery.trim()) {
            setSearchResults(null);
            return;
        }
        setLoading(true);
        try {
            const resp = await apiFetch('/v1/memories/search/', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ query: searchQuery, limit: 50 }),
            });
            const data = await resp.json();
            setSearchResults(data.results || []);
        } catch (e) {
            console.error('Search failed:', e);
            setError('Search failed');
        }
        setLoading(false);
    };

    const handleClearSearch = () => {
        setSearchQuery('');
        setSearchResults(null);
    };

    const handleDelete = async (id) => {
        try {
            const resp = await apiFetch(`/v1/memories/${id}`, { method: 'DELETE' });
            if (!resp.ok) throw new Error('Delete failed');
            setShowDeleteConfirm(null);
            setError(null);
            if (searchResults) {
                setSearchResults(searchResults.filter(m => m.id !== id));
            } else {
                fetchMemories();
            }
        } catch (e) {
            console.error('Delete failed:', e);
            setError('Failed to delete memory');
        }
    };

    // Hard delete returns the structured CLI shape on success and
    // an HTTPException body on auth/validation/no-match. The modal
    // surfaces backend `detail` text inline; the row only leaves
    // the visible list when deleted_total >= 1.
    const handleHardDelete = async (id, reason) => {
        const params = new URLSearchParams({
            hard: 'true',
            reason,
        }).toString();
        const resp = await apiFetch(
            `/v1/memories/${id}?${params}`,
            { method: 'DELETE' },
        );
        let body = null;
        try { body = await resp.json(); } catch { /* tolerate */ }
        if (!resp.ok) {
            // Surface the backend message as-is so operators can
            // see exactly why the deletion was refused (gate off,
            // missing reason, scope dir missing, etc.).
            const detail = body?.detail || body?.message ||
                `Hard delete failed (HTTP ${resp.status})`;
            throw new Error(detail);
        }
        // Success path. Remove from whichever list is on screen.
        if (searchResults) {
            setSearchResults(searchResults.filter(m => m.id !== id));
        } else {
            setMemories(memories.filter(m => m.id !== id));
            setTotal(t => Math.max(0, t - 1));
        }
        return body;
    };

    const handleUpdate = async (id, updates) => {
        try {
            const resp = await apiFetch(`/v1/memories/${id}`, {
                method: 'PUT',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(updates),
            });
            if (!resp.ok) throw new Error('Update failed');
            setEditingMemory(null);
            setError(null);
            fetchMemories();
        } catch (e) {
            console.error('Update failed:', e);
            setError('Failed to update memory');
        }
    };

    const handleAdd = async (content, memoryType, importance) => {
        try {
            const resp = await apiFetch('/v1/memories/', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ content, memory_type: memoryType, importance }),
            });
            if (!resp.ok) throw new Error('Add failed');
            setShowAddModal(false);
            setError(null);
            fetchMemories();
        } catch (e) {
            console.error('Add failed:', e);
            setError('Failed to add memory');
        }
    };

    // Source-of-truth for the list panel:
    //   - Events tab → eventMemories (fetched from /v1/memories/events).
    //   - Stored + active search → searchResults.
    //   - Stored, no search → memories (fetched from /v1/memories/).
    const displayItems = tab === 'events'
        ? eventMemories
        : (searchResults || memories);
    const activeTotal = tab === 'events' ? eventTotal : total;
    const totalPages = (tab === 'stored' && searchResults)
        ? 1
        : Math.ceil(activeTotal / pageSize);

    // Operator never reads scope content — server returns 403
    // on every memory route. Render a clear permission message
    // instead of a memory list that's just full of error
    // states. The /ui/ops route is where operators belong.
    if (isOperator) {
        return (
            <div
                data-testid="memory-page-operator-blocked"
                className="h-full flex items-center justify-center p-6"
            >
                <div className="max-w-md text-center space-y-3">
                    <h1 className="text-xl font-semibold text-foreground">
                        Operator account
                    </h1>
                    <p className="text-sm text-secondary">
                        This account has no content access. Memory
                        list, search, and edit are owner / member /
                        viewer only.
                    </p>
                    <p className="text-xs text-muted">
                        Use <code className="px-1 rounded bg-white/5">/ui/ops</code> for
                        deployment status, or run scope-level tooling
                        from the operator host.
                    </p>
                </div>
            </div>
        );
    }

    return (
        <div className="h-full overflow-y-auto p-6 space-y-6 scrollbar-thin">
            {/* Header */}
            <div className="flex items-center justify-between">
                <div>
                    <h1 className="text-2xl font-bold bg-clip-text text-transparent bg-gradient-to-r from-cyan-400 to-blue-500">
                        Memory Manager
                    </h1>
                    <div className="text-xs text-white/50 font-mono">
                        {tab === 'events'
                            ? `${eventTotal} event memories`
                            : `${total} memories stored`}
                    </div>
                </div>
                {/* Add Memory: hidden for viewer (read-only) and
                    while role is still loading. Server enforces
                    member/owner via require_role on POST. */}
                {canWrite && (
                    <button
                        onClick={() => setShowAddModal(true)}
                        data-testid="add-memory-btn"
                        className="flex items-center gap-2 px-4 py-2 bg-primary rounded-lg text-sm font-medium hover:bg-primary/80 transition-colors"
                    >
                        <Plus size={16} /> Add Memory
                    </button>
                )}
            </div>

            {/* Tabs: Stored (DB-backed) vs Events (events.jsonl) */}
            <div className="flex border-b border-border">
                <button
                    onClick={() => switchTab('stored')}
                    data-testid="tab-stored"
                    className={`px-4 py-2 text-sm font-medium border-b-2 -mb-px transition-colors ${
                        tab === 'stored'
                            ? 'border-primary text-primary'
                            : 'border-transparent text-muted hover:text-foreground'
                    }`}
                >
                    Stored
                </button>
                <button
                    onClick={() => switchTab('events')}
                    data-testid="tab-events"
                    className={`px-4 py-2 text-sm font-medium border-b-2 -mb-px transition-colors ${
                        tab === 'events'
                            ? 'border-primary text-primary'
                            : 'border-transparent text-muted hover:text-foreground'
                    }`}
                    title="Event-backed memory timeline (read-only). Sourced from events.jsonl."
                >
                    Events
                </button>
            </div>

            {/* Search + Filters */}
            <div className="flex flex-col md:flex-row gap-4">
                <div className="flex-1 flex gap-2">
                    {/* Search is Stored-only in v1 — events.jsonl read
                        path doesn't yet expose substring filtering. */}
                    {tab === 'stored' && (
                        <>
                            <div className="flex-1 relative">
                                <input
                                    type="text"
                                    value={searchQuery}
                                    onChange={(e) => setSearchQuery(e.target.value)}
                                    onKeyDown={(e) => e.key === 'Enter' && handleSearch()}
                                    placeholder="Search memories..."
                                    className="w-full bg-surface border border-border rounded-lg px-4 py-2.5 pl-10 text-sm text-foreground placeholder:text-muted focus:outline-none focus:border-primary/50"
                                />
                                <Search size={16} className="absolute left-3 top-3 text-muted" />
                            </div>
                            {searchResults && (
                                <button onClick={handleClearSearch} className="px-3 py-2 text-sm text-muted hover:text-foreground bg-surface border border-border rounded-lg">
                                    Clear
                                </button>
                            )}
                        </>
                    )}
                </div>

                <div className="flex gap-2">
                    <select
                        value={typeFilter}
                        onChange={(e) => setTypeFilter(e.target.value)}
                        className="bg-surface border border-border rounded-lg px-3 py-2 text-sm text-foreground"
                    >
                        {MEMORY_TYPES.map(t => (
                            <option key={t} value={t}>{t === 'all' ? 'All Types' : t}</option>
                        ))}
                    </select>
                    <select
                        value={regionFilter}
                        onChange={(e) => setRegionFilter(e.target.value)}
                        className="bg-surface border border-border rounded-lg px-3 py-2 text-sm text-foreground"
                    >
                        {BRAIN_REGIONS.map(r => (
                            <option key={r} value={r}>{r === 'all' ? 'All Regions' : r.replace('_', ' ')}</option>
                        ))}
                    </select>
                    <select
                        value={layerFilter}
                        onChange={(e) => setLayerFilter(e.target.value)}
                        title="Layered memory taxonomy: interaction events (greetings, low-salience) vs facts/preferences/conversation"
                        className="bg-surface border border-border rounded-lg px-3 py-2 text-sm text-foreground"
                    >
                        {MEMORY_LAYERS.map(l => (
                            <option key={l} value={l}>{l === 'all' ? 'All Layers' : l}</option>
                        ))}
                    </select>
                    <div className="flex rounded-lg border border-border overflow-hidden">
                        <button
                            onClick={() => setViewMode('card')}
                            className={`p-2 ${viewMode === 'card' ? 'bg-primary/20 text-primary' : 'bg-surface text-muted hover:text-foreground'}`}
                        >
                            <LayoutGrid size={16} />
                        </button>
                        <button
                            onClick={() => setViewMode('list')}
                            className={`p-2 ${viewMode === 'list' ? 'bg-primary/20 text-primary' : 'bg-surface text-muted hover:text-foreground'}`}
                        >
                            <List size={16} />
                        </button>
                    </div>
                </div>
            </div>

            {/* Error Banner */}
            {error && (
                <div className="flex items-center justify-between bg-red-500/10 border border-red-500/20 rounded-lg px-4 py-2 text-sm text-red-400">
                    <span>{error}</span>
                    <button onClick={() => setError(null)} className="text-red-400 hover:text-red-300 ml-4">
                        <X size={14} />
                    </button>
                </div>
            )}

            {/* Content */}
            {loading ? (
                <div className="text-center py-20 text-white/50 animate-pulse">Loading memories...</div>
            ) : displayItems.length === 0 ? (
                <div className="text-center py-20 text-white/30">
                    {tab === 'events'
                        ? 'No event memories yet.'
                        : (searchResults
                            ? 'No results found.'
                            : 'No stored DB memories; event memories may still exist.')}
                </div>
            ) : viewMode === 'card' ? (
                <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-4">
                    {displayItems.map(m => (
                        <MemoryCard
                            key={m.id}
                            memory={m}
                            onEdit={() => setEditingMemory(m)}
                            onDelete={() => setShowDeleteConfirm(m.id)}
                            canWrite={canWrite}
                            canSoftDelete={canSoftDelete}
                            hardDeleteEnabled={hardDeleteEnabled}
                            onHardDelete={() => setShowHardDeleteModal(m)}
                        />
                    ))}
                </div>
            ) : (
                <div className="space-y-2">
                    {displayItems.map(m => (
                        <MemoryRow
                            key={m.id}
                            memory={m}
                            onEdit={() => setEditingMemory(m)}
                            onDelete={() => setShowDeleteConfirm(m.id)}
                            canWrite={canWrite}
                            canSoftDelete={canSoftDelete}
                            hardDeleteEnabled={hardDeleteEnabled}
                            onHardDelete={() => setShowHardDeleteModal(m)}
                        />
                    ))}
                </div>
            )}

            {/* Pagination */}
            {!searchResults && totalPages > 1 && (
                <div className="flex items-center justify-center gap-4 pt-4">
                    <button
                        onClick={() => setPage(p => Math.max(1, p - 1))}
                        disabled={page === 1}
                        className="p-2 rounded-lg bg-surface border border-border text-muted hover:text-foreground disabled:opacity-30"
                    >
                        <ChevronLeft size={16} />
                    </button>
                    <span className="text-sm text-secondary">
                        Page {page} of {totalPages}
                    </span>
                    <button
                        onClick={() => setPage(p => Math.min(totalPages, p + 1))}
                        disabled={page === totalPages}
                        className="p-2 rounded-lg bg-surface border border-border text-muted hover:text-foreground disabled:opacity-30"
                    >
                        <ChevronRight size={16} />
                    </button>
                </div>
            )}

            {/* Edit Modal */}
            <AnimatePresence>
                {editingMemory && (
                    <EditModal
                        memory={editingMemory}
                        onSave={(updates) => handleUpdate(editingMemory.id, updates)}
                        onClose={() => setEditingMemory(null)}
                    />
                )}
            </AnimatePresence>

            {/* Add Modal */}
            <AnimatePresence>
                {showAddModal && (
                    <AddModal
                        onSave={handleAdd}
                        onClose={() => setShowAddModal(false)}
                    />
                )}
            </AnimatePresence>

            {/* Delete Confirm */}
            <AnimatePresence>
                {showDeleteConfirm && (
                    <DeleteConfirmModal
                        onConfirm={() => handleDelete(showDeleteConfirm)}
                        onCancel={() => setShowDeleteConfirm(null)}
                    />
                )}
            </AnimatePresence>

            {/* Hard Delete Modal */}
            <AnimatePresence>
                {showHardDeleteModal && (
                    <HardDeleteModal
                        memory={showHardDeleteModal}
                        onConfirm={(reason) =>
                            handleHardDelete(showHardDeleteModal.id, reason)
                        }
                        onClose={() => setShowHardDeleteModal(null)}
                    />
                )}
            </AnimatePresence>
        </div>
    );
}

function MemoryCard({ memory, onEdit, onDelete, canWrite, canSoftDelete, hardDeleteEnabled, onHardDelete }) {
    // Event-sourced rows are read-only in v1: no edit, no soft
    // delete, no hard delete. The badge in the metadata row tells
    // the operator what kind of memory they're looking at.
    const isEvent = memory.metadata?.source === 'event';
    const regionColor = {
        hippocampus: 'border-blue-500/30',
        temporal_lobe: 'border-green-500/30',
        amygdala: 'border-red-500/30',
        prefrontal: 'border-yellow-500/30',
        basal_ganglia: 'border-purple-500/30',
    }[memory.brain_region] || 'border-white/10';

    return (
        <div className={`bg-white/5 rounded-xl p-4 border ${regionColor} hover:bg-white/8 transition-colors group`}>
            <div className="flex items-start justify-between mb-2">
                <div className="flex items-center gap-2">
                    <Brain size={12} className="text-primary/50" />
                    <span className="text-[10px] uppercase text-muted font-mono">{memory.brain_region?.replace('_', ' ')}</span>
                </div>
                {!isEvent && (canWrite || canSoftDelete || hardDeleteEnabled) && (
                    <div className="flex gap-1 opacity-0 group-hover:opacity-100 transition-opacity">
                        {canWrite && (
                            <button onClick={onEdit} title="Edit" data-testid="edit-btn" className="p-1 text-muted hover:text-foreground"><Edit3 size={12} /></button>
                        )}
                        {canSoftDelete && (
                            <button onClick={onDelete} title="Soft delete (hide from retrieval)" data-testid="soft-delete-btn" className="p-1 text-muted hover:text-red-400"><Trash2 size={12} /></button>
                        )}
                        {hardDeleteEnabled && (
                            <button
                                onClick={onHardDelete}
                                title="Permanently delete (operator action)"
                                data-testid="hard-delete-btn"
                                className="p-1 text-red-500/70 hover:text-red-400"
                            >
                                <AlertTriangle size={12} />
                            </button>
                        )}
                    </div>
                )}
            </div>
            <p className="text-sm text-foreground/80 line-clamp-3 mb-3">{memory.content}</p>
            <div className="flex items-center justify-between text-[10px] text-muted">
                <div className="flex items-center gap-1">
                    <span className="px-1.5 py-0.5 rounded bg-white/5">{memory.memory_type}</span>
                    <LayerChip layer={memory.metadata?.type} interaction_type={memory.metadata?.interaction_type} />
                    {isEvent && <EventSourceBadge />}
                </div>
                <span>{memory.timestamp ? new Date(memory.timestamp).toLocaleDateString() : ''}</span>
            </div>
            {memory.score != null && (
                <div className="mt-2 text-[10px] text-primary/60">Score: {memory.score.toFixed(3)}</div>
            )}
        </div>
    );
}

function MemoryRow({ memory, onEdit, onDelete, canWrite, canSoftDelete, hardDeleteEnabled, onHardDelete }) {
    const isEvent = memory.metadata?.source === 'event';
    return (
        <div className="flex items-center gap-4 bg-white/5 rounded-lg p-3 border border-white/5 hover:bg-white/8 transition-colors group">
            <div className="w-24 text-[10px] text-muted uppercase font-mono">{memory.brain_region?.replace('_', ' ')}</div>
            <div className="w-20 text-[10px] text-muted"><span className="px-1.5 py-0.5 rounded bg-white/5">{memory.memory_type}</span></div>
            <div className="w-28 text-[10px] flex items-center gap-1">
                <LayerChip layer={memory.metadata?.type} interaction_type={memory.metadata?.interaction_type} />
                {isEvent && <EventSourceBadge />}
            </div>
            <div className="flex-1 text-sm text-foreground/80 truncate">{memory.content}</div>
            <div className="text-[10px] text-muted w-24">{memory.timestamp ? new Date(memory.timestamp).toLocaleDateString() : ''}</div>
            {!isEvent && (canWrite || canSoftDelete || hardDeleteEnabled) && (
                <div className="flex gap-1 opacity-0 group-hover:opacity-100 transition-opacity">
                    {canWrite && (
                        <button onClick={onEdit} title="Edit" data-testid="edit-btn" className="p-1 text-muted hover:text-foreground"><Edit3 size={14} /></button>
                    )}
                    {canSoftDelete && (
                        <button onClick={onDelete} title="Soft delete (hide from retrieval)" data-testid="soft-delete-btn" className="p-1 text-muted hover:text-red-400"><Trash2 size={14} /></button>
                    )}
                    {hardDeleteEnabled && (
                        <button
                            onClick={onHardDelete}
                            title="Permanently delete (operator action)"
                            data-testid="hard-delete-btn"
                        className="p-1 text-red-500/70 hover:text-red-400"
                    >
                        <AlertTriangle size={14} />
                    </button>
                )}
                </div>
            )}
        </div>
    );
}

function EditModal({ memory, onSave, onClose }) {
    const [content, setContent] = useState(memory.content || '');
    const [importance, setImportance] = useState(memory.importance || 0.5);

    return (
        <motion.div
            initial={{ opacity: 0 }} animate={{ opacity: 1 }} exit={{ opacity: 0 }}
            className="fixed inset-0 bg-black/60 backdrop-blur-sm z-50 flex items-center justify-center"
            onClick={onClose}
        >
            <motion.div
                initial={{ scale: 0.96 }} animate={{ scale: 1 }} exit={{ scale: 0.96 }}
                className="w-full max-w-lg bg-surface border border-border rounded-xl p-6 space-y-4"
                onClick={(e) => e.stopPropagation()}
            >
                <div className="flex items-center justify-between">
                    <h3 className="text-sm font-semibold text-foreground">Edit Memory</h3>
                    <button onClick={onClose} className="text-muted hover:text-foreground"><X size={18} /></button>
                </div>
                <textarea
                    value={content}
                    onChange={(e) => setContent(e.target.value)}
                    rows={5}
                    className="w-full bg-black/20 border border-border rounded-lg p-3 text-sm text-foreground resize-none focus:outline-none focus:border-primary/50"
                />
                <div className="flex items-center gap-3">
                    <label className="text-xs text-muted">Importance:</label>
                    <input
                        type="range" min="0" max="1" step="0.1"
                        value={importance}
                        onChange={(e) => setImportance(parseFloat(e.target.value))}
                        className="flex-1"
                    />
                    <span className="text-xs text-foreground w-8">{importance.toFixed(1)}</span>
                </div>
                <div className="flex justify-end gap-2">
                    <button onClick={onClose} className="px-4 py-2 text-sm text-muted hover:text-foreground border border-border rounded-lg">Cancel</button>
                    <button onClick={() => onSave({ content, importance })} className="px-4 py-2 text-sm bg-primary rounded-lg hover:bg-primary/80">Save</button>
                </div>
            </motion.div>
        </motion.div>
    );
}

function AddModal({ onSave, onClose }) {
    const [content, setContent] = useState('');
    const [memoryType, setMemoryType] = useState('episodic');
    const [importance, setImportance] = useState(0.5);

    return (
        <motion.div
            initial={{ opacity: 0 }} animate={{ opacity: 1 }} exit={{ opacity: 0 }}
            className="fixed inset-0 bg-black/60 backdrop-blur-sm z-50 flex items-center justify-center"
            onClick={onClose}
        >
            <motion.div
                initial={{ scale: 0.96 }} animate={{ scale: 1 }} exit={{ scale: 0.96 }}
                className="w-full max-w-lg bg-surface border border-border rounded-xl p-6 space-y-4"
                onClick={(e) => e.stopPropagation()}
            >
                <div className="flex items-center justify-between">
                    <h3 className="text-sm font-semibold text-foreground">Add Memory</h3>
                    <button onClick={onClose} className="text-muted hover:text-foreground"><X size={18} /></button>
                </div>
                <textarea
                    value={content}
                    onChange={(e) => setContent(e.target.value)}
                    rows={5}
                    placeholder="Enter memory content..."
                    className="w-full bg-black/20 border border-border rounded-lg p-3 text-sm text-foreground resize-none focus:outline-none focus:border-primary/50 placeholder:text-muted"
                />
                <div className="flex gap-4">
                    <div className="flex-1">
                        <label className="text-xs text-muted block mb-1">Type</label>
                        <select
                            value={memoryType}
                            onChange={(e) => setMemoryType(e.target.value)}
                            className="w-full bg-black/20 border border-border rounded-lg px-3 py-2 text-sm text-foreground"
                        >
                            <option value="episodic">Episodic</option>
                            <option value="semantic">Semantic</option>
                            <option value="procedural">Procedural</option>
                            <option value="working">Working</option>
                        </select>
                    </div>
                    <div className="flex-1">
                        <label className="text-xs text-muted block mb-1">Importance: {importance.toFixed(1)}</label>
                        <input
                            type="range" min="0" max="1" step="0.1"
                            value={importance}
                            onChange={(e) => setImportance(parseFloat(e.target.value))}
                            className="w-full mt-2"
                        />
                    </div>
                </div>
                <div className="flex justify-end gap-2">
                    <button onClick={onClose} className="px-4 py-2 text-sm text-muted hover:text-foreground border border-border rounded-lg">Cancel</button>
                    <button
                        onClick={() => content.trim() && onSave(content, memoryType, importance)}
                        disabled={!content.trim()}
                        className="px-4 py-2 text-sm bg-primary rounded-lg hover:bg-primary/80 disabled:opacity-30"
                    >
                        Add
                    </button>
                </div>
            </motion.div>
        </motion.div>
    );
}

// Provenance badge — rendered when a memory was sourced from
// events.jsonl (i.e. metadata.source === 'event'). Distinct from
// LayerChip so the operator can tell "this row came from the event
// log" apart from the layered taxonomy (interaction / fact / etc).
function EventSourceBadge() {
    return (
        <span
            data-testid="event-source-badge"
            title="Sourced from events.jsonl (read-only)"
            className="inline-block px-1.5 py-0.5 rounded border text-[10px] bg-amber-500/10 text-amber-300 border-amber-500/30 font-mono"
        >
            EVENT
        </span>
    );
}

function LayerChip({ layer, interaction_type }) {
    if (!layer) return null;
    const cfg = LAYER_BADGE[layer] || { label: layer, tone: 'bg-white/5 text-white/60 border-white/10' };
    const label = interaction_type
        ? `${cfg.label} · ${interaction_type}`
        : cfg.label;
    return (
        <span className={`inline-block px-1.5 py-0.5 rounded border text-[10px] ${cfg.tone}`}>
            {label}
        </span>
    );
}

function HardDeleteModal({ memory, onConfirm, onClose }) {
    const [reason, setReason] = useState('');
    const [confirmWord, setConfirmWord] = useState('');
    const [submitting, setSubmitting] = useState(false);
    const [errorMsg, setErrorMsg] = useState(null);

    // Two independent gates: typed-DELETE AND non-empty reason.
    // Both must pass to enable the destructive button. The
    // backend re-checks reason; UI gate is purely defensive.
    const ready = confirmWord === 'DELETE' && reason.trim().length > 0;

    const submit = async () => {
        if (!ready || submitting) return;
        setSubmitting(true);
        setErrorMsg(null);
        try {
            await onConfirm(reason.trim());
            onClose();
        } catch (e) {
            setErrorMsg(e?.message || 'Hard delete failed');
            setSubmitting(false);
        }
    };

    return (
        <motion.div
            initial={{ opacity: 0 }} animate={{ opacity: 1 }} exit={{ opacity: 0 }}
            className="fixed inset-0 bg-black/70 backdrop-blur-sm z-50 flex items-center justify-center"
            onClick={onClose}
        >
            <motion.div
                initial={{ scale: 0.96 }} animate={{ scale: 1 }} exit={{ scale: 0.96 }}
                className="w-full max-w-md bg-surface border border-red-500/40 rounded-xl p-6 space-y-4"
                onClick={(e) => e.stopPropagation()}
            >
                <div className="flex items-center gap-2">
                    <AlertTriangle size={18} className="text-red-400" />
                    <h3 className="text-sm font-semibold text-red-300">Permanently delete memory?</h3>
                </div>
                <div className="text-xs text-secondary space-y-2">
                    <p>
                        This runs the hard-delete cascade across the
                        scope's stores and emits a
                        <code className="text-[11px] px-1 mx-1 rounded bg-white/5">DELETE_TOMBSTONE</code>
                        audit event. Subsequent recall reads honour the
                        deletion.
                    </p>
                    <p className="text-amber-300/80">
                        Old backups taken before now still contain this
                        memory. Hard delete here does NOT rewrite
                        backups, the embedding cache, or any
                        in-flight replay scope.
                    </p>
                    <p className="font-mono text-[10px] text-muted truncate">
                        id: {memory.id}
                    </p>
                </div>

                <div className="space-y-1.5">
                    <label className="text-xs text-muted block">
                        Reason (recorded in tombstone, required)
                    </label>
                    <input
                        type="text"
                        value={reason}
                        onChange={(e) => setReason(e.target.value)}
                        placeholder="e.g. gdpr ticket #42"
                        data-testid="hard-delete-reason"
                        className="w-full bg-black/30 border border-border rounded-lg px-3 py-2 text-sm text-foreground placeholder:text-muted focus:outline-none focus:border-red-500/50"
                    />
                </div>

                <div className="space-y-1.5">
                    <label className="text-xs text-muted block">
                        Type <code className="text-[11px] px-1 rounded bg-white/5 text-red-300">DELETE</code> to confirm
                    </label>
                    <input
                        type="text"
                        value={confirmWord}
                        onChange={(e) => setConfirmWord(e.target.value)}
                        placeholder="DELETE"
                        autoComplete="off"
                        data-testid="hard-delete-confirm"
                        className="w-full bg-black/30 border border-border rounded-lg px-3 py-2 text-sm text-foreground font-mono placeholder:text-muted focus:outline-none focus:border-red-500/50"
                    />
                </div>

                {errorMsg && (
                    <div
                        data-testid="hard-delete-error"
                        className="text-xs text-red-300 bg-red-500/10 border border-red-500/30 rounded-lg px-3 py-2"
                    >
                        {errorMsg}
                    </div>
                )}

                <div className="flex justify-end gap-2 pt-2">
                    <button
                        onClick={onClose}
                        disabled={submitting}
                        className="px-4 py-2 text-sm text-muted hover:text-foreground border border-border rounded-lg disabled:opacity-30"
                    >
                        Cancel
                    </button>
                    <button
                        onClick={submit}
                        disabled={!ready || submitting}
                        data-testid="hard-delete-submit"
                        className="px-4 py-2 text-sm bg-red-500 text-white rounded-lg hover:bg-red-600 disabled:opacity-30 disabled:cursor-not-allowed"
                    >
                        {submitting ? 'Deleting…' : 'Permanently delete'}
                    </button>
                </div>
            </motion.div>
        </motion.div>
    );
}

function DeleteConfirmModal({ onConfirm, onCancel }) {
    return (
        <motion.div
            initial={{ opacity: 0 }} animate={{ opacity: 1 }} exit={{ opacity: 0 }}
            className="fixed inset-0 bg-black/60 backdrop-blur-sm z-50 flex items-center justify-center"
            onClick={onCancel}
        >
            <motion.div
                initial={{ scale: 0.96 }} animate={{ scale: 1 }} exit={{ scale: 0.96 }}
                className="w-full max-w-sm bg-surface border border-border rounded-xl p-6 space-y-4"
                onClick={(e) => e.stopPropagation()}
            >
                <h3 className="text-sm font-semibold text-foreground">Delete Memory?</h3>
                <p className="text-sm text-secondary">
                    Soft-delete: the memory is hidden from retrieval. The
                    raw event still exists in the audit log
                    (<code className="text-xs">events.jsonl</code>) and any
                    backup taken before now still contains it. A
                    full hard-delete cascade is a separate operator action.
                </p>
                <div className="flex justify-end gap-2">
                    <button onClick={onCancel} className="px-4 py-2 text-sm text-muted hover:text-foreground border border-border rounded-lg">Cancel</button>
                    <button onClick={onConfirm} className="px-4 py-2 text-sm bg-red-500 text-white rounded-lg hover:bg-red-600">Delete</button>
                </div>
            </motion.div>
        </motion.div>
    );
}
