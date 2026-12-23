import React, { useState, useEffect, useLayoutEffect, useRef, useMemo } from 'react';
import { Youtube, Instagram, ChevronDown, Check, Activity, Scissors, Settings, Plus, X, Terminal, Shield, Globe, RotateCcw, Calendar, AlertTriangle, KeyRound, Loader2, Download } from 'lucide-react';
import KeyInput from './components/KeyInput';
import MediaInput from './components/MediaInput';
import GoogleAccounts from './components/GoogleAccounts';
import McpConnectCard from './components/McpConnectCard';
import ResultCard from './components/ResultCard';
import ProcessingAnimation from './components/ProcessingAnimation';
import StatusChip from './components/StatusChip';
import JobTimeline from './components/JobTimeline';
import JobsPanel from './components/JobsPanel';
import Skeleton from './components/ui/Skeleton';
import { deriveStage } from './lib/jobStage';
import ClipEditor from './components/ClipEditor';
import ReframeEditor from './components/ReframeEditor';
import PublishQueueTab from './components/PublishQueueTab';
import { usePublishQueueAvailable } from './lib/publishQueueApi';
import Button from './components/ui/Button';
import ThemeToggle from './components/ui/ThemeToggle';
import Modal from './components/ui/Modal';
import { apiFetch, apiJson } from './lib/api';

// Enhanced "Encryption" using XOR + Base64 with a Salt
// This is better than plain Base64 but still client-side.
const SECRET_KEY = import.meta.env.VITE_ENCRYPTION_KEY || "SilentShorts-Static-Salt-Change-Me";
const ENCRYPTION_PREFIX = "ENC:";

const encrypt = (text) => {
  if (!text) return '';
  try {
    const xor = text.split('').map((c, i) =>
      String.fromCharCode(c.charCodeAt(0) ^ SECRET_KEY.charCodeAt(i % SECRET_KEY.length))
    ).join('');
    return ENCRYPTION_PREFIX + btoa(xor);
  } catch (e) {
    console.error("Encryption failed", e);
    return text;
  }
};

const decrypt = (text) => {
  if (!text) return '';
  if (text.startsWith(ENCRYPTION_PREFIX)) {
    try {
      const raw = text.slice(ENCRYPTION_PREFIX.length);
      // Check if it's plain base64 or our custom XOR (simple try)
      const xor = atob(raw);
      const result = xor.split('').map((c, i) =>
        String.fromCharCode(c.charCodeAt(0) ^ SECRET_KEY.charCodeAt(i % SECRET_KEY.length))
      ).join('');
      return result;
    } catch (e) {
      // Fallback if decryption fails (might be old plain text)
      return '';
    }
  }
  // Backward compatibility: If no prefix, assume old plain text (or return empty if you want to force re-login)
  // For migration: Return text as is, so it populates the field, and next save will encrypt it.
  return text;
};

// Simple TikTok icon sine Lucide might not have it or it varies
const TikTokIcon = () => (
  <svg width="16" height="16" viewBox="0 0 24 24" fill="currentColor">
    <path d="M19.589 6.686a4.793 4.793 0 0 1-3.77-4.245V2h-3.445v13.672a2.896 2.896 0 0 1-5.201 1.743l-.002-.001.002.001a2.895 2.895 0 0 1 3.183-4.51v-3.5a6.329 6.329 0 0 0-5.394 10.692 6.33 6.33 0 0 0 10.857-4.424V8.687a8.182 8.182 0 0 0 4.773 1.526V6.79a4.831 4.831 0 0 1-1.003-.104z" />
  </svg>
);

const formatRetention = (seconds) => {
  if (seconds >= 86400) return `${Math.round(seconds / 86400)} day${seconds >= 172800 ? 's' : ''}`;
  if (seconds >= 3600) return `${Math.round(seconds / 3600)} hour${seconds >= 7200 ? 's' : ''}`;
  return `${Math.max(1, Math.round(seconds / 60))} min`;
};

const SESSION_KEY = 'silentshorts_session';
const TABS = ['dashboard', 'publish-queue', 'settings'];

// The server's own explanation for a rejected/failed job, readable: FastAPI
// answers {"detail": "..."} or {"detail": {"message": ...}}. Showing the raw
// JSON (or a generic "failed") hid actionable reasons such as "this video is
// only 30s long".
const readableError = (raw) => {
  const text = String(raw || '').trim();
  try {
    const body = JSON.parse(text);
    const d = body?.detail ?? body;
    if (typeof d === 'string' && d) return d.slice(0, 300);
    if (d && typeof d.message === 'string') return d.message.slice(0, 300);
  } catch (_) { /* not JSON */ }
  return text.replace(/^Error:\s*/, '').slice(0, 300) || 'Something went wrong.';
};
// Matches the JOB_RETENTION_SECONDS default. A restore whose job was
// already purged server-side fails gracefully and clears the saved session.
const SESSION_MAX_AGE = 86400000; // 24 hours

// Mock polling function
const pollJob = async (jobId) => {
  const res = await apiFetch(`/api/status/${jobId}`);
  if (!res.ok) throw new Error('Status check failed');
  return res.json();
};

function App() {
  // {youtubeUrlEnabled, jobRetentionSeconds, localLlm}; empty until it loads.
  const [config, setConfig] = useState({});
  useEffect(() => { apiJson('/api/config').then(setConfig).catch(() => {}); }, []);
  const { jobRetentionSeconds, localLlm } = config;
  // Where the clipped stretch starts in the source (s), when the job took only a part.
  const [sourceStart, setSourceStart] = useState(0);
  // {position, ahead, eta_seconds} while the job waits in line, else null.
  const [queueInfo, setQueueInfo] = useState(null);
  // Why the last job could not start or failed, in plain words (or '').
  const [jobError, setJobError] = useState('');
  const [apiKey, setApiKey] = useState(localStorage.getItem('gemini_key') || '');
  // ElevenLabs API State - Load encrypted
  const [elevenLabsKey, setElevenLabsKey] = useState(() => {
    const stored = localStorage.getItem('elevenLabsKey_v1');
    if (stored) return decrypt(stored);
    return '';
  });

  // Optional Twitch app ({id, secret}) for viewer-clip ranking, sent as the
  // X-Twitch-* headers with a job. Encrypted like the other keys.
  const [twitch, setTwitch] = useState(() => {
    try { return JSON.parse(decrypt(localStorage.getItem('twitchApp_v1') || '') || '{}'); } catch (_) { return {}; }
  });
  const saveTwitch = (id, secret) => {
    setTwitch({ id, secret });
    if (id || secret) localStorage.setItem('twitchApp_v1', encrypt(JSON.stringify({ id, secret })));
    else localStorage.removeItem('twitchApp_v1');
  };
  const [showKeyModal, setShowKeyModal] = useState(false);
  const [jobId, setJobId] = useState(null);
  const [status, setStatus] = useState('idle'); // idle, processing, complete, error
  const [results, setResults] = useState(null);
  // Best clips first. The backend hands them back in transcript order, which
  // buries the strongest one wherever it happens to fall in the video — and
  // the first card is the one people actually watch and publish.
  //
  // The ORIGINAL array position travels with each clip and is what gets passed
  // down as `index`: it is the clip's identity everywhere else (clip_index on
  // /api/subtitle and /api/edit, the clip-N.mp4 download name). Sorting the
  // array itself would silently repoint all of that at the wrong clip.
  const rankedClips = useMemo(() => {
    const clips = results?.clips;
    if (!Array.isArray(clips)) return [];
    return clips
      .map((clip, index) => ({ clip, index }))
      .sort((a, b) => {
        const sa = Number.isFinite(a.clip?.predicted_score) ? a.clip.predicted_score : -1;
        const sb = Number.isFinite(b.clip?.predicted_score) ? b.clip.predicted_score : -1;
        // Ties (and clips with no score at all) keep transcript order.
        return sb - sa || a.index - b.index;
      });
  }, [results]);
  // Bulk subtitles: apply one style to every clip of the job (triggered from
  // within a clip's subtitle modal via "apply to all").
  const [bulkSub, setBulkSub] = useState({ running: false, current: 0, total: 0, errors: 0 });
  const [downloadingAll, setDownloadingAll] = useState(false);
  // Pre-flight quality gate: { info: {max_height, min_height, cookies_invalid}, data }
  const [qualityGate, setQualityGate] = useState(null);
  const [logs, setLogs] = useState([]);
  // When each server log line arrived (epoch s, parallel to logs), from /api/status.
  const [logTimes, setLogTimes] = useState([]);
  // Server-side job state (queued | processing | completed | failed): the
  // timeline needs it, the local `status` only knows processing/complete/error.
  const [serverStatus, setServerStatus] = useState('queued');
  // The last submitted request, so the error state can offer a real Retry.
  const lastRequestRef = useRef(null);
  // Phones: the source monitor of a settled job sits behind a disclosure.
  const [showSource, setShowSource] = useState(false);
  // Completion swaps the scroller (results panel -> page): carry the offset over.
  const pageScrollRef = useRef(null);
  const resultsPanelRef = useRef(null);
  const resultsScrollTop = useRef(0);
  useLayoutEffect(() => {
    if (status === 'processing' || !pageScrollRef.current || !resultsPanelRef.current || !resultsScrollTop.current) return;
    pageScrollRef.current.scrollTop = resultsPanelRef.current.offsetTop + resultsScrollTop.current;
    resultsScrollTop.current = 0;
  }, [status]);
  const jobInfo = useMemo(() => deriveStage({
    status: status === 'complete' ? 'completed' : status === 'error' ? 'failed' : serverStatus,
    logs,
    queue: queueInfo,
  }), [status, serverStatus, logs, queueInfo]);
  const [processingMedia, setProcessingMedia] = useState(null);
  const [activeTab, setActiveTab] = useState('dashboard'); // one of TABS
  const [sessionRecovered, setSessionRecovered] = useState(false);
  // Clip editor overlay: index of the clip being edited, or null.
  const [editingClip, setEditingClip] = useState(null);
  // How much the server is working on or has in line, for the menu.
  const [runningCount, setRunningCount] = useState(0);
  const [reframingClip, setReframingClip] = useState(null);

  // Silent-success "saved" states for the settings key inputs (docs/design.md: no alert popups)
  const [elevenLabsSaved, setElevenLabsSaved] = useState(false);

  // Sync state for original video playback
  const [syncedTime, setSyncedTime] = useState(0);
  const [isSyncedPlaying, setIsSyncedPlaying] = useState(false);
  const [syncTrigger, setSyncTrigger] = useState(0);

  const handleClipPlay = (startTime) => {
    // Clip times are relative to the processed stretch; the preview plays the
    // whole source, so a picked range shifts them by its start.
    setSyncedTime(startTime + sourceStart);
    setIsSyncedPlaying(true);
    setSyncTrigger(prev => prev + 1);
  };

  const handleClipPause = () => {
    setIsSyncedPlaying(false);
  };

  // A recut replaced the clip's server file with a fresh render: point the clip
  // at it, and let the ResultCard remount from the new file.
  const handleClipRerendered = (index, data) => {
    setResults((prev) => {
      if (!prev?.clips?.[index]) return prev;
      const clips = prev.clips.slice();
      clips[index] = {
        ...clips[index],
        video_url: data.new_video_url,
        start: data.start,
        end: data.end,
        recipe: data.recipe,
      };
      return { ...prev, clips };
    });
  };

  // Apply one subtitle style to every clip of the job, sequentially.
  const handleBulkSubtitles = async (options) => {
    const clips = results?.clips || [];
    const total = clips.length;
    if (!total) return;
    setBulkSub({ running: true, current: 0, total, errors: 0 });
    let errors = 0;
    for (let i = 0; i < total; i++) {
      setBulkSub({ running: true, current: i + 1, total, errors });
      try {
        const res = await apiFetch('/api/subtitle', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            job_id: jobId,
            clip_index: i,
            position: options.position,
            font_size: options.fontSize,
            font_name: options.fontName,
            font_color: options.fontColor,
            border_color: options.borderColor,
            border_width: options.borderWidth,
            bg_color: options.bgColor,
            bg_opacity: options.bgOpacity,
            style: options.style || 'pill',
            highlight_color: options.highlightColor || '#FFD700',
            effect: options.effect || 'none',
            base_opacity: options.baseOpacity ?? 1.0,
            uppercase: options.uppercase || false,
            reveal: options.reveal || false,
            shadow: options.shadow || 0,
            max_chars: options.maxChars ?? null,
            max_duration: options.maxDuration ?? null,
            // Chain from the clip's current server file (its video_url basename).
            input_filename: (clips[i].video_url || '').split('/').pop(),
          }),
        });
        if (!res.ok) errors++;
      } catch {
        errors++;
      }
    }
    setBulkSub({ running: false, current: total, total, errors });
    // Refresh results so each ResultCard picks up its new subtitled video_url.
    try {
      const data = await pollJob(jobId);
      if (data.result) setResults(data.result);
    } catch { /* keep current results */ }
  };

  const handleDownloadAll = async () => {
    if (!jobId) return;
    setDownloadingAll(true);
    try {
      const res = await apiFetch(`/api/jobs/${jobId}/download-all`);
      if (!res.ok) throw new Error(await res.text());
      const blob = await res.blob();
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = `silentshorts_clips_${(jobId || '').slice(0, 8)}.zip`;
      document.body.appendChild(a);
      a.click();
      a.remove();
      URL.revokeObjectURL(url);
    } catch (e) {
      alert(`Download failed: ${e.message}`);
    } finally {
      setDownloadingAll(false);
    }
  };

  // Session Recovery: Restore on mount
  useEffect(() => {
    try {
      const saved = localStorage.getItem(SESSION_KEY);
      if (!saved) return;
      const session = JSON.parse(saved);
      if (Date.now() - session.timestamp > SESSION_MAX_AGE) {
        localStorage.removeItem(SESSION_KEY);
        return;
      }
      if (session.jobId && session.status && session.status !== 'idle') {
        setJobId(session.jobId);
        setResults(session.results || null);
        setSourceStart(session.sourceStart || 0);
        // Restore the source preview. Older sessions (or uploads) saved no
        // media, so fall back to the backend-served source for this job.
        setProcessingMedia(session.processingMedia || { type: 'server', payload: `/api/source/${session.jobId}` });
        if (TABS.includes(session.activeTab)) setActiveTab(session.activeTab);
        // A processing job resumes polling; a settled one just shows its results.
        setStatus(session.status);
        setSessionRecovered(true);
        setTimeout(() => setSessionRecovered(false), 5000);
      }
    } catch (e) {
      localStorage.removeItem(SESSION_KEY);
    }
  }, []);

  // Session Recovery: Save state changes
  useEffect(() => {
    if (status === 'idle') {
      localStorage.removeItem(SESSION_KEY);
      return;
    }
    try {
      // URL (YouTube) media serializes as-is. Uploaded 'file' media is a blob
      // that can't be persisted, so point the recovered preview at the source
      // served by the backend instead of dropping it.
      let persistMedia = null;
      if (processingMedia?.type === 'url') persistMedia = processingMedia;
      else if (processingMedia && jobId) persistMedia = { type: 'server', payload: `/api/source/${jobId}` };
      const sessionData = {
        jobId,
        status,
        results,
        sourceStart,
        processingMedia: persistMedia,
        activeTab,
        timestamp: Date.now()
      };
      localStorage.setItem(SESSION_KEY, JSON.stringify(sessionData));
    } catch (e) {
      // localStorage full or serialization error - ignore
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [jobId, status, results, sourceStart, activeTab]);

  useEffect(() => {
    if (apiKey) localStorage.setItem('gemini_key', apiKey);
    else localStorage.removeItem('gemini_key');
  }, [apiKey]);

  useEffect(() => {
    if (elevenLabsKey) {
      localStorage.setItem('elevenLabsKey_v1', encrypt(elevenLabsKey));
    }
  }, [elevenLabsKey]);

  useEffect(() => {
    let interval;
    let live = true;
    if (status === 'processing' && jobId) {
      interval = setInterval(async () => {
        try {
          const data = await pollJob(jobId);
          if (!live) return; // another job was opened while this answer was on its way
          console.log("Job status:", data);

          // Update results if available (real-time)
          if (data.result) {
            setResults(data.result);
          }

          if (data.partial) setSourceStart(Number(data.partial.start_seconds) || 0);
          setServerStatus(data.status);
          setQueueInfo(data.status === 'queued' && data.queue ? data.queue : null);

          if (data.status === 'completed') {
            setQueueInfo(null);
            setStatus('complete');
            clearInterval(interval);
          } else if (data.status === 'failed' || data.status === 'cancelled') {
            setStatus('error');
            const errorMsg = data.error || (data.logs && data.logs.length > 0 ? data.logs[data.logs.length - 1] : "Process failed");
            setJobError(readableError(errorMsg));
            // Keep the failing response's own lines: they place the stage and
            // belong in Raw logs.
            setLogs(data.logs?.length ? [...data.logs, "Error: " + errorMsg] : (prev => [...prev, "Error: " + errorMsg]));
            if (data.logs?.length) setLogTimes(data.log_times || []);
            clearInterval(interval);
          } else {
            // Update logs if available
            if (data.logs) {
              setLogs(data.logs);
              setLogTimes(data.log_times || []);
            }
          }
        } catch (e) {
          console.error("Polling error", e);
        }
      }, 2000);
    }
    return () => { live = false; clearInterval(interval); };
  }, [status, jobId]);

  // A server running the moment picker on a local LLM (LLM_BASE_URL) needs no
  // Gemini key for the core pipeline.
  const keyMissing = !apiKey && !localLlm;

  // Deep links into a tab: #app?tab=settings. Read once per hash change, then the
  // query is dropped so a reload does not keep forcing the tab.
  useEffect(() => {
    const apply = () => {
      const hash = window.location.hash || '';
      if (!hash.startsWith('#app?')) return;
      const tab = new URLSearchParams(hash.slice(5)).get('tab');
      if (!TABS.includes(tab)) return;
      setActiveTab(tab);
      try { window.history.replaceState(null, '', '#app'); } catch (_) { /* ignore */ }
    };
    apply();
    window.addEventListener('hashchange', apply);
    return () => window.removeEventListener('hashchange', apply);
  }, []);

  const handleProcess = async (data, forceLowQuality = false) => {
    if (keyMissing) {
      setShowKeyModal(true);
      return;
    }
    lastRequestRef.current = { data, forceLowQuality };
    setServerStatus('queued');
    setStatus('processing');
    setJobError('');
    setLogs(["Starting process..."]);
    setLogTimes([Date.now() / 1000]);
    setResults(null);
    setProcessingMedia(data);
    setQualityGate(null);
    setSourceStart(0);

    try {
      let body;
      const headers = apiKey ? { 'X-Gemini-Key': apiKey } : {};
      if (twitch.id && twitch.secret) {
        headers['X-Twitch-Client-Id'] = twitch.id;
        headers['X-Twitch-Client-Secret'] = twitch.secret;
      }

      // Advanced generation controls: only sent when the user set them, so the
      // default request stays byte-identical to the pre-feature one.
      const advanced = {
        target_clips: data.targetClips || null,
        clip_min_seconds: data.clipMinSeconds || null,
        clip_max_seconds: data.clipMaxSeconds || null,
        // Sent explicitly both ways: absent means off for raw API callers,
        // but the dashboard always states the user's choice.
        auto_hook: data.autoHook ? '1' : '0',
        auto_hook_style: data.autoHook ? (data.autoHookStyle || 'pill') : null,
        // 'auto' is the server default, so only a deliberate choice travels.
        layouts: data.layout && data.layout !== 'auto' ? data.layout : null,
        // The stretch to clip (seconds); absent = from the start / to the end.
        source_start: data.sourceStart ?? null,
        source_end: data.sourceEnd ?? null,
      };

      if (data.type === 'url') {
        headers['Content-Type'] = 'application/json';
        body = JSON.stringify({
          url: data.payload,
          acknowledged: !!data.acknowledged,
          output_format: data.outputFormat || 'auto',
          force_low_quality: forceLowQuality,
          ...Object.fromEntries(Object.entries(advanced).filter(([, v]) => v != null)),
        });
      } else {
        const formData = new FormData();
        formData.append('file', data.payload);
        formData.append('acknowledged', data.acknowledged ? 'true' : 'false');
        formData.append('output_format', data.outputFormat || 'auto');
        for (const [k, v] of Object.entries(advanced)) {
          if (v != null) formData.append(k, v);
        }
        body = formData;
      }

      const res = await apiFetch('/api/process', { method: 'POST', headers, body });

      if (!res.ok) throw new Error(await res.text());
      const resData = await res.json();

      // Quality gate: the source is below the min resolution — ask before burning
      // 20 min on it. On confirm we resend with force_low_quality.
      if (resData.needs_confirmation) {
        setStatus('idle');
        setQualityGate({ info: resData.quality_check, data });
        return;
      }

      setJobId(resData.job_id);
      setSourceStart(Number(resData.partial?.start_seconds) || 0);
    } catch (e) {
      const reason = readableError(e.message);
      setJobError(reason);
      setStatus('error');
      setLogs(l => [...l, `Error starting job: ${reason}`]);
    }
  };

  const handleReset = () => {
    setStatus('idle');
    setJobId(null);
    setResults(null);
    setLogs([]);
    setLogTimes([]);
    setProcessingMedia(null);
    setSourceStart(0);
    setQueueInfo(null);
    setJobError('');
    localStorage.removeItem(SESSION_KEY);
  };

  // Show a job of the running panel in the workspace; polling fills it in.
  const openJob = (id) => {
    handleReset();
    setEditingClip(null);
    setReframingClip(null);
    lastRequestRef.current = null;
    setProcessingMedia({ type: 'server', payload: `/api/source/${id}` });
    setJobId(id);
    setServerStatus('queued');
    setStatus('processing');
  };

  // --- UI Components ---

  // One nav definition drives the desktop rail and the phone's bottom tab bar.
  const publishQueueAvailable = usePublishQueueAvailable();
  const navItems = [
    { id: 'dashboard', icon: Scissors, label: 'Clip Generator', short: 'clips', count: runningCount },
    ...(publishQueueAvailable ? [{ id: 'publish-queue', icon: Calendar, label: 'Publish queue', short: 'queue' }] : []),
    { id: 'settings', icon: Settings, label: 'Settings', short: 'settings' },
  ];
  const activeNav = navItems.find((n) => n.id === activeTab);

  // Desktop rail: icon-only from md, labelled from lg. Below md it is gone
  // entirely — an unlabelled 80px rail ate a fifth of a phone screen.
  const Sidebar = () => (
    <aside aria-label="Sidebar" className="hidden md:flex w-16 lg:w-52 bg-paper2 border-r border-rule flex-col h-full shrink-0 transition-[width] duration-200 ease-out">
      <a href="#app" onClick={() => setActiveTab('dashboard')} className="h-14 px-4 flex items-center justify-center lg:justify-start gap-2.5 shrink-0 border-b border-rule" title="silentshorts home" aria-label="silentshorts home">
        <div className="w-7 h-7 bg-paper3 rounded-sm flex items-center justify-center shrink-0 overflow-hidden">
          <img src="/logo-silentshorts.png" alt="Logo" className="w-full h-full object-cover" />
        </div>
        <span className="font-display lowercase text-[15px] tracking-tight text-ink hidden lg:block">silentshorts</span>
      </a>

      <nav aria-label="Sections" className="flex-1 px-2.5 py-3 space-y-0.5 overflow-y-auto custom-scrollbar">
        {navItems.map((item) => {
          const NavIcon = item.icon;
          const isActive = activeTab === item.id;
          return (
            <button
              key={item.id}
              onClick={() => setActiveTab(item.id)}
              title={item.label}
              aria-current={isActive ? 'page' : undefined}
              className={`relative w-full min-h-10 flex items-center justify-center lg:justify-start gap-2.5 px-2.5 py-2 rounded-input transition-colors duration-150 ${isActive ? 'bg-paper3 text-ink' : 'text-muted hover:text-ink hover:bg-paper3/60'}`}
            >
              <NavIcon size={18} className={`shrink-0 ${isActive ? 'text-brass' : ''}`} />
              <span className={`text-[13px] sr-only lg:not-sr-only lg:block flex-1 text-left truncate ${isActive ? 'font-medium' : ''}`}>{item.label}</span>
              {item.count > 0 && (
                <span className="absolute top-1 right-1 lg:static min-w-4 px-1 rounded-full bg-brass/20 text-brass text-[10px] leading-4 text-center tabular">
                  {item.count}<span className="sr-only"> running or waiting</span>
                </span>
              )}
            </button>
          );
        })}
      </nav>

      <div className="p-2.5 border-t border-rule">
        <a
          href="https://github.com/DrunkTrader/silentshorts"
          target="_blank"
          rel="noopener noreferrer"
          aria-label="Open source on GitHub"
          className="flex items-center gap-2 px-3 py-2 text-xs text-muted hover:text-ink transition-colors duration-150 rounded-input justify-center lg:justify-start"
        >
          <svg height="14" viewBox="0 0 16 16" version="1.1" width="14" aria-hidden="true" fill="currentColor" className="shrink-0"><path fillRule="evenodd" d="M8 0C3.58 0 0 3.58 0 8c0 3.54 2.29 6.53 5.47 7.59.4.07.55-.17.55-.38 0-.19-.01-.82-.01-1.49-2.01.37-2.53-.49-2.69-.94-.09-.23-.48-.94-.82-1.13-.28-.15-.68-.52-.01-.53.63-.01 1.08.58 1.23.82.72 1.21 1.87.87 2.33.66.07-.52.28-.87.51-1.07-1.78-.2-3.64-.89-3.64-3.95 0-.87.31-1.59.82-2.15-.08-.2-.36-1.02.08-2.12 0 0 .67-.21 2.2.82.64-.18 1.32-.27 2-.27.68 0 1.36.09 2 .27 1.53-1.04 2.2-.82 2.2-.82.44 1.1.16 1.92.08 2.12.51.56.82 1.27.82 2.15 0 3.07-1.87 3.75-3.65 3.95.29.25.54.73.54 1.48 0 1.07-.01 1.93-.01 2.2 0 .21.15.46.55.38A8.013 8.013 0 0016 8c0-4.42-3.58-8-8-8z"></path></svg>
          <span className="hidden lg:block truncate">Open source</span>
        </a>
      </div>
    </aside>
  );

  // Bottom tab bar. A flex sibling of the scrolling pane rather than `fixed`, so
  // nothing ever hides behind it and no pane needs compensating padding.
  const MobileTabBar = () => (
    <nav aria-label="Primary" className="md:hidden shrink-0 border-t border-rule bg-paper2/95 backdrop-blur-sm safe-bottom">
      <div className="flex items-stretch">
        {navItems.map((item) => {
          const NavIcon = item.icon;
          const isActive = activeTab === item.id;
          return (
            <button
              key={item.id}
              onClick={() => setActiveTab(item.id)}
              aria-current={isActive ? 'page' : undefined}
              className={`flex-1 min-w-0 flex flex-col items-center justify-center gap-1 py-2 min-h-[56px] transition-colors ${isActive ? 'text-ink' : 'text-muted active:text-ink2'}`}
            >
              <NavIcon size={19} className={isActive ? 'text-brass' : ''} />
              <span className="text-[11px] leading-none truncate max-w-full px-0.5">{item.short}{item.count > 0 && ` (${item.count})`}</span>
            </button>
          );
        })}
      </div>
    </nav>
  );

  return (
    /* h-dvh where supported: on mobile Safari/Chrome `100vh` is the tallest the
       viewport ever gets, so a h-screen shell hides its own bottom bar behind
       the browser chrome until the user scrolls. */
    <div className="flex h-screen supports-[height:100dvh]:h-[100dvh] bg-paper overflow-hidden">
      <button
        type="button"
        onClick={() => { const el = document.getElementById('source-url'); if (el) el.focus(); else document.querySelector('main')?.focus(); }}
        className="sr-only focus:not-sr-only focus:fixed focus:top-2 focus:left-2 focus:z-[100] btn-primary px-4 py-2 text-xs"
      >
        Skip to create
      </button>
      {Sidebar()}

      <div className="flex-1 min-w-0 flex flex-col h-full overflow-hidden relative">
        {/* Top Header */}
        <header className="h-14 border-b border-rule bg-paper flex items-center justify-between gap-2 px-3 sm:px-6 shrink-0 z-10">
          <div className="flex items-center gap-2 sm:gap-3 min-w-0">
            <span className="text-[15px] md:text-sm font-medium text-ink truncate">{activeNav?.label || 'silentshorts'}</span>
            {status !== 'idle' && (
              <Button
                variant="quiet"
                onClick={handleReset}
                className="px-3 py-1.5 text-xs shrink-0"
                aria-label="New Project"
              >
                <Plus size={14} />
                <span className="hidden sm:inline">New Project</span>
              </Button>
            )}
          </div>

          <div className="flex items-center gap-2 sm:gap-4 shrink-0">
            <ThemeToggle />

            {/* Hidden below sm: the standing banner underneath already says the
                same thing, and two warnings in a 360px header is just noise. */}
            {keyMissing && (
              <button
                onClick={() => setActiveTab('settings')}
                className="badge-warn hover:brightness-125 transition-all hidden sm:inline-flex"
                title="Add your Gemini API key"
              >
                <AlertTriangle size={12} />
                Gemini API key missing
              </button>
            )}
          </div>
        </header>
        <main tabIndex={-1} className="flex-1 min-h-0 min-w-0 flex flex-col outline-none">

        {/* Missing key banner, on every screen but Settings */}
        {keyMissing && activeTab !== 'settings' && (
          <div className="mx-3 sm:mx-6 mt-2 sm:mt-3 px-3 sm:px-4 py-2 sm:py-2.5 bg-warn/10 border border-warn/25 rounded-card flex items-center justify-between gap-2.5 sm:gap-4 shrink-0 animate-fade">
            <div className="flex items-start sm:items-center gap-2.5 sm:gap-3 text-sm text-ink2 min-w-0 flex-1">
              <KeyRound size={16} className="shrink-0 text-warn mt-0.5 sm:mt-0" />
              <div className="min-w-0">
                <span className="font-medium text-ink">Gemini API key missing.</span>{' '}
                <span className="text-muted hidden sm:inline">Set it to use SilentShorts.</span>
              </div>
            </div>
            <Button variant="quiet" onClick={() => setActiveTab('settings')} className="px-3 py-1.5 text-xs shrink-0">
              Go to Settings
            </Button>
          </div>
        )}

        {/* Session Recovery Banner */}
        {sessionRecovered && (
          <div className="mx-3 sm:mx-6 mt-2 px-3.5 sm:px-4 py-3 bg-paper2 border border-rule rounded-card flex items-start justify-between gap-3 animate-fade shrink-0">
            <div className="flex items-start sm:items-center gap-2 text-sm text-ink2 flex-wrap min-w-0">
              <RotateCcw size={16} className="text-brass shrink-0 mt-0.5 sm:mt-0" />
              <span className="font-medium">Session recovered</span>
              <span className="text-muted text-xs">Your previous work has been restored.</span>
            </div>
            <button
              onClick={() => setSessionRecovered(false)}
              aria-label="dismiss"
              className="text-muted hover:text-ink transition-colors shrink-0 -m-1 p-1"
            >
              <X size={16} />
            </button>
          </div>
        )}

        <JobsPanel visible={activeTab === 'dashboard'} openJobId={status === 'idle' ? null : jobId} onOpen={openJob} onCount={setRunningCount} />

        {/* Main Workspace */}
        <div className="flex-1 overflow-hidden relative">

          {/* View: Settings */}
          {activeTab === 'settings' && (
            <div className="h-full overflow-y-auto p-4 sm:p-8 max-w-2xl mx-auto animate-fade">
              <div className="space-y-2 mb-8">
                <h1 className="font-display lowercase text-2xl text-ink">Settings</h1>
                <p className="flex items-center gap-2 text-xs text-muted">
                  <Shield size={12} className="text-ok shrink-0" /> Privacy: keys only live in your browser (sent to backend just to process)
                </p>
              </div>
              <GoogleAccounts />
              <div className="mb-6"><McpConnectCard /></div>
              <KeyInput onKeySet={setApiKey} savedKey={apiKey}
                twitchId={twitch.id} twitchSecret={twitch.secret} onTwitchSet={saveTwitch} />

              <div className="card p-4 sm:p-6 mt-8">
                <div className="flex items-center gap-3 mb-4">
                  <div className="w-9 h-9 rounded-input bg-paper3 flex items-center justify-center shrink-0">
                    <Globe size={16} className="text-brass" />
                  </div>
                  <h2 className="text-base font-medium text-ink lowercase">Video Translation</h2>
                </div>
                <p className="text-xs text-muted mb-6 leading-relaxed">
                  Translate your clips to different languages using <strong>ElevenLabs</strong> AI dubbing
                  (billed by ElevenLabs to your own key).
                </p>
                <div className="space-y-4">
                  <label className="block text-sm text-muted">ElevenLabs API Key</label>
                  <div className="flex flex-col sm:flex-row gap-2">
                    <input
                      type="password"
                      value={elevenLabsKey}
                      onChange={(e) => setElevenLabsKey(e.target.value)}
                      className="input-field"
                      aria-label="ElevenLabs API key" placeholder="sk_..."
                    />
                    <button
                      onClick={() => {
                        if (elevenLabsKey) {
                          localStorage.setItem('elevenLabsKey_v1', encrypt(elevenLabsKey));
                          setElevenLabsSaved(true);
                          setTimeout(() => setElevenLabsSaved(false), 2000);
                        }
                      }}
                      className={elevenLabsSaved ? 'badge-ok px-4' : 'btn-quiet py-2 px-4 text-sm'}
                    >
                      {elevenLabsSaved ? <><Check size={12} /> saved</> : 'Save'}
                    </button>
                  </div>
                  <div className="text-xs text-muted leading-relaxed">
                    Get your API key from ElevenLabs to enable video translation.
                    <div className="mt-3 grid grid-cols-1 sm:grid-cols-2 gap-2">
                      <a href="https://elevenlabs.io/sign-up" target="_blank" rel="noopener noreferrer" className="p-2 border border-rule rounded-input hover:bg-paper3 transition-colors flex flex-col gap-1">
                        <span className="text-ink2 font-medium">1. Sign Up</span>
                        <span className="text-xs text-muted">Create account</span>
                      </a>
                      <a href="https://elevenlabs.io/app/settings/api-keys" target="_blank" rel="noopener noreferrer" className="p-2 border border-rule rounded-input hover:bg-paper3 transition-colors flex flex-col gap-1">
                        <span className="text-ink2 font-medium">2. API Key</span>
                        <span className="text-xs text-muted">Generate key</span>
                      </a>
                    </div>
                    <br />
                    <span className="text-muted">
                      Keys are only stored in your browser. They are sent to the backend only to process your request, never stored server-side.
                    </span>
                  </div>
                </div>
              </div>
            </div>
          )}

          {activeTab === 'publish-queue' && (
            <div className="h-full overflow-y-auto custom-scrollbar animate-fade">
              <div className="max-w-6xl mx-auto p-4 sm:p-6 md:p-8">
                <PublishQueueTab />
              </div>
            </div>
          )}

          {/* View: Dashboard (Idle) */}
          {activeTab === 'dashboard' && status === 'idle' && (
            <div className="h-full overflow-y-auto custom-scrollbar animate-fade">
              {/* Studio canvas: the source panel on the left, the empty output
                  bin (where the 9:16 clips will land) on the right from lg. */}
              <div className="w-full max-w-5xl mx-auto px-4 py-3 sm:px-8 sm:py-10 lg:py-14 grid gap-10 lg:grid-cols-[minmax(0,1fr)_15rem] lg:items-start">
              {/* On a phone the hero used to fill the fold on its own and push
                  the uploader — the whole point of the screen — below it. The
                  eyebrow, the display size and the gaps all shrink first. */}
              <div className="min-w-0 w-full text-left space-y-4 sm:space-y-6">
                <div className="space-y-2 sm:space-y-3">
                  <h1 className="font-display lowercase text-2xl sm:text-3xl lg:text-4xl leading-tight text-balance text-ink">
                    Turn one long video into clips worth posting
                  </h1>
                  <p className="text-muted text-base leading-snug hidden sm:block max-w-md">
                    Paste a link or drop a file. The AI finds the moments, cuts them vertical and writes the hooks.
                  </p>
                  {/* The same pipeline is an MCP server: point people at the
                      one place that explains how to drive it from an agent. */}
                  <p className="text-xs text-muted hidden sm:block">
                    Or let an agent do it:{' '}
                    <a
                      href="#app"
                      onClick={(e) => { e.preventDefault(); setActiveTab('settings'); }}
                      className="text-ink2 underline underline-offset-2 hover:text-brass transition-colors"
                    >
                      connect Claude, Cursor or n8n →
                    </a>
                  </p>
                </div>

                <MediaInput onProcess={handleProcess} urlEnabled={config.youtubeUrlEnabled !== false} />

                <div className="hidden sm:flex flex-wrap items-center gap-6 text-muted text-sm">
                  <span className="flex items-center gap-2"><Youtube size={16} /> YouTube</span>
                  <span className="flex items-center gap-2"><Instagram size={16} /> Instagram</span>
                  <span className="flex items-center gap-2"><TikTokIcon /> TikTok</span>
                </div>
              </div>

              {/* Empty state for the output: the shape of what comes back. */}
              <div className="hidden lg:flex aspect-[9/16] rounded-card border border-dashed border-rule2 bg-paper2 flex-col items-center justify-center gap-3 p-6 text-center lg:mt-1">
                <span className="w-10 h-10 rounded-full bg-paper3 flex items-center justify-center" aria-hidden="true">
                  <Scissors size={18} className="text-muted" />
                </span>
                <p className="text-sm font-medium text-ink2">your clips land here</p>
                <p className="text-xs text-muted leading-relaxed">vertical cuts with hooks, best first. preview, caption and download them from this screen.</p>
              </div>
              </div>
            </div>
          )}

          {/* View: Processing / Results (Split View) */}
          {activeTab === 'dashboard' && (status === 'processing' || status === 'complete' || status === 'error') && (
            <div ref={pageScrollRef} className={`h-full flex flex-col gap-3 md:gap-4 p-3 md:p-4 overflow-y-auto custom-scrollbar animate-fade ${status === 'processing' ? 'md:flex-row md:overflow-y-hidden' : ''}`}>

              {/* Left Panel: Preview & Status */}
              {/* Settled (done or failed): a slim status bar over full-width results. */}
              <div className={`${status === 'processing' ? 'w-full md:w-[55%] lg:w-[60%] md:h-full flex flex-col md:shrink p-3.5 sm:p-6 md:overflow-y-auto' : `w-full flex flex-col ${processingMedia ? 'md:grid md:grid-cols-[minmax(0,1fr)_11rem] md:gap-x-5' : ''} p-3.5 sm:p-5`} shrink-0 card custom-scrollbar transition-all duration-200 ease-out ${status === 'error' ? 'order-2 md:order-none' : ''}`}>
                <div className={`${status === 'processing' ? 'mb-4 sm:mb-6' : 'mb-3'} flex items-center justify-between gap-2`}>
                  <h2 className="text-sm font-medium text-ink lowercase flex items-center gap-2 whitespace-nowrap">
                    <Activity className={`text-brass ${status === 'processing' ? 'animate-pulse' : ''}`} size={18} />
                    Live Analysis
                  </h2>
                  <StatusChip stage={jobInfo.stage} failed={jobInfo.failed} />
                </div>

                {/* Waiting in line: say where and for how long. */}
                {status === 'processing' && queueInfo && (
                  <div className="mb-4 rounded-card border border-brass/40 bg-brass/5 px-4 py-3 text-sm">
                    <p className="text-ink">
                      {queueInfo.ahead === 0
                        ? 'You are next in line. Starting in a moment…'
                        : <>You are <b>#{queueInfo.position}</b> in line · about <b>{Math.max(1, Math.round(queueInfo.eta_seconds / 60))} min</b></>}
                    </p>
                  </div>
                )}

                {/* Video Preview */}
                {processingMedia && (
                  <div className={status === 'processing' ? '' : `${showSource ? 'order-last mt-3' : 'hidden'} md:block md:order-none md:mt-0 md:col-start-2 md:row-start-1 md:row-span-3 [&>div]:!mb-0 [&>div]:!aspect-video`}>
                  <ProcessingAnimation
                    media={processingMedia}
                    isComplete={status === 'complete'}
                    syncedTime={syncedTime}
                    isSyncedPlaying={isSyncedPlaying}
                    syncTrigger={syncTrigger}
                  />
                  </div>
                )}

                <h1 className="sr-only">Your clips</h1>
                <JobTimeline info={jobInfo} compact={status !== 'processing'} />

                {status !== 'processing' && processingMedia && (
                  <button
                    type="button"
                    onClick={() => setShowSource((v) => !v)}
                    aria-expanded={showSource}
                    className="md:hidden self-start mb-2 text-xs text-muted underline underline-offset-2"
                  >
                    {showSource ? 'Hide source' : 'View source'}
                  </button>
                )}

                {/* Raw logs: native <details>, collapsed, Enter/Space toggle. */}
                <details className="group/logs rounded-card border border-rule bg-paper overflow-hidden">
                  <summary className="px-3.5 sm:px-4 py-2.5 flex items-center justify-between gap-2 cursor-pointer select-none list-none [&::-webkit-details-marker]:hidden bg-paper2">
                    <span className="readout flex items-center gap-2 whitespace-nowrap"><Terminal size={12} /> Raw logs</span>
                    <span className="flex items-center gap-2 text-muted">
                      {logs.length > 0 && <span className="readout normal-case tabular">{logs.length}</span>}
                      <ChevronDown size={16} className="transition-transform duration-200 group-open/logs:rotate-180" />
                    </span>
                  </summary>
                  <div className="max-h-64 p-3.5 sm:p-4 overflow-y-auto font-mono text-[11px] sm:text-xs space-y-1.5 custom-scrollbar text-muted break-words border-t border-rule">
                    {logs.map((log, i) => (
                      <div key={i} className={`flex gap-2 ${log.toLowerCase().includes('error') ? 'text-danger' : 'text-muted'}`}>
                        <span className="text-muted opacity-50 shrink-0 hidden sm:inline tabular-nums">
                          {logTimes[i] ? new Date(logTimes[i] * 1000).toLocaleTimeString() : ''}
                        </span>
                        <span className="min-w-0 break-words">{log}</span>
                      </div>
                    ))}
                  </div>
                </details>
              </div>

              {/* Right Panel: Results Grid */}
              {/* The clips sit straight on the canvas, not in a card of cards. */}
              <div ref={resultsPanelRef} className={`${status === 'processing' ? 'w-full md:w-[45%] lg:w-[40%] md:h-full md:shrink' : 'w-full'} flex flex-col shrink-0 px-0.5 pt-2 sm:px-1 transition-all duration-200 ease-out ${status === 'error' ? 'order-1 md:order-none' : ''}`}>
                <div className="mb-4 sm:mb-6 shrink-0 space-y-3">
                  <h2 className="font-display lowercase text-lg sm:text-xl tracking-tight text-ink flex flex-wrap items-center gap-2">
                    <span className="mr-auto">Generated Shorts</span>
                    {results?.clips?.length > 0 && (
                      <span className="readout bg-paper3 px-2.5 py-1 rounded-full">
                        {results.clips.length} Clips
                      </span>
                    )}
                    {results?.cost_analysis && (
                      <span className="readout bg-paper3 px-2.5 py-1 rounded-full" title={`Input: ${results.cost_analysis.input_tokens} | Output: ${results.cost_analysis.output_tokens}`}>
                        GEMINI · ${results.cost_analysis.total_cost.toFixed(5)}
                      </span>
                    )}
                  </h2>
                  {results?.clips?.length > 0 && status === 'complete' && (
                    <div className="flex sm:justify-end">
                      <button
                        onClick={handleDownloadAll}
                        disabled={downloadingAll}
                        className="btn-ghost px-3 py-2 text-xs flex-1 sm:flex-none"
                        title="Download all clips as a ZIP"
                      >
                        {downloadingAll
                          ? <><Loader2 size={14} className="animate-spin" />zipping…</>
                          : <><Download size={14} />download all</>}
                      </button>
                    </div>
                  )}
                </div>

                {/* The retention sweep really deletes them: say so while they are here. */}
                {status === 'complete' && results?.clips?.length > 0 && jobRetentionSeconds > 0 && (
                  <div className="mb-2 px-3 py-2.5 rounded-input bg-paper3 border border-paper3 text-sm">
                    <span className="text-ink">Clips are kept for {formatRetention(jobRetentionSeconds)}, then deleted.</span>{' '}
                    <span className="text-muted">Download what you want to keep, or raise JOB_RETENTION_SECONDS in your env.</span>
                  </div>
                )}

                <div onScroll={(e) => { if (status === 'processing') resultsScrollTop.current = e.currentTarget.scrollTop; }} className={`flex-1 p-1 ${status === 'processing' ? 'overflow-y-auto custom-scrollbar' : ''}`}>
                  {results && results.clips && results.clips.length > 0 ? (
                    <div className={`grid gap-4 pb-10 ${status === 'complete' ? 'grid-cols-[repeat(auto-fill,minmax(min(100%,260px),1fr))]' : 'grid-cols-1'}`}>
                      {rankedClips.map(({ clip, index: i }) => (
                        <ResultCard
                          key={`${jobId}-${i}-${clip.video_url || ''}`}
                          clip={clip}
                          index={i}
                          jobId={jobId}
                          onEditClip={setEditingClip}
                          onReframeClip={setReframingClip}
                          geminiApiKey={apiKey}
                          elevenLabsKey={elevenLabsKey}
                          onPlay={handleClipPlay}
                          onPause={handleClipPause}
                          onBulkSubtitle={handleBulkSubtitles}
                          clipCount={results.clips.length}
                          bulkProgress={bulkSub}
                        />
                      ))}
                    </div>
                  ) : (
                    status === 'processing' ? (
                      <div className="grid gap-4 pb-10 grid-cols-1" aria-busy="true" aria-label="Waiting for clips">
                        {/* Same shape as the ResultCard that replaces it: a capped 9:16 frame over the title. */}
                        {[0, 1, 2].map((n) => (
                          <div key={n} className="card overflow-hidden" style={{ opacity: 1 - n * 0.25 }}>
                            <Skeleton className="aspect-[9/16] w-full max-w-[calc(52vh*0.5625)] sm:max-w-[calc(62vh*0.5625)] mx-auto !rounded-none" />
                            <div className="p-4 space-y-2">
                              <Skeleton className="h-4 w-3/4" />
                              <Skeleton className="h-3 w-1/2" />
                            </div>
                          </div>
                        ))}
                      </div>
                    ) : status === 'error' ? (
                      <div role="alert" className="h-full min-h-[200px] flex flex-col items-start justify-center gap-3 px-2">
                        <span className="w-10 h-10 rounded-full bg-danger/10 flex items-center justify-center" aria-hidden="true">
                          <AlertTriangle size={18} className="text-danger" />
                        </span>
                        <h3 className="font-display text-2xl text-ink">That run did not finish.</h3>
                        <p className="text-sm text-muted max-w-md">{jobError || 'Something stopped the job before any clip was ready.'}</p>
                        <div className="flex gap-2 mt-1">
                          {lastRequestRef.current && (
                            <button type="button" className="btn-primary px-4 py-2 text-sm" onClick={() => handleProcess(lastRequestRef.current.data, lastRequestRef.current.forceLowQuality)}>
                              Retry
                            </button>
                          )}
                          <button type="button" className="btn-ghost px-4 py-2 text-sm" onClick={handleReset}>Start over</button>
                        </div>
                      </div>
                    ) : null
                  )}
                </div>
              </div>

            </div>
          )}

        </div>
        </main>

        {/* Phone navigation. A flex sibling of the scrolling pane, not a fixed
            overlay, so content is never trapped behind it. */}
        {MobileTabBar()}
      </div>

      {/* Missing API Key Modal */}
      <Modal
        isOpen={showKeyModal}
        onClose={() => setShowKeyModal(false)}
        eyebrow="SETUP"
        title="Gemini API Key Required"
        footer={
          <div className="flex gap-3">
            <button
              onClick={() => setShowKeyModal(false)}
              className="btn-ghost flex-1 px-4 py-2 text-sm"
            >
              Cancel
            </button>
            <button
              onClick={() => { setShowKeyModal(false); setActiveTab('settings'); }}
              className="btn-primary flex-1 px-4 py-2 text-sm"
            >
              Go to Settings
            </button>
          </div>
        }
      >
        <div className="space-y-2">
          <ol className="text-xs text-muted space-y-1 list-decimal list-inside">
            <li>Go to <a href="https://aistudio.google.com/app/apikey" target="_blank" rel="noopener noreferrer" className="text-brass underline">aistudio.google.com/app/apikey</a></li>
            <li>Sign in with your Google account</li>
            <li>Click "Create API Key" (there is a free tier)</li>
            <li>Copy the key and paste it below</li>
          </ol>
          <input
            type="text"
            aria-label="Gemini API key" placeholder="Paste your Gemini API key here..."
            className="input-field"
            onKeyDown={(e) => {
              if (e.key === 'Enter' && e.target.value.trim()) {
                setApiKey(e.target.value.trim());
                setShowKeyModal(false);
              }
            }}
          />
        </div>
      </Modal>

      {/* Pre-flight quality gate */}
      {qualityGate && (
        <Modal isOpen={true} onClose={() => setQualityGate(null)} size="md" eyebrow="HEADS UP" title="low source quality">
          <div className="space-y-4">
            <p className="text-sm text-ink2">
              YouTube only offers <span className="text-brass font-semibold">{qualityGate.info.max_height}p</span> for this video
              (below the {qualityGate.info.min_height}p we recommend). Processing anyway will produce lower-quality clips.
            </p>
            {qualityGate.info.cookies_invalid && (
              <p className="text-xs text-muted">
                Your YouTube cookies look expired — refreshing them (export again from an incognito window) often unlocks HD.
              </p>
            )}
            <div className="flex gap-2 justify-end pt-2">
              <button onClick={() => setQualityGate(null)} className="btn-ghost">cancel</button>
              <button
                onClick={() => { const d = qualityGate.data; setQualityGate(null); handleProcess(d, true); }}
                className="btn-primary"
              >
                process anyway
              </button>
            </div>
          </div>
        </Modal>
      )}

      {editingClip !== null && results?.clips?.[editingClip] && (
        <ClipEditor
          jobId={jobId}
          clipIndex={editingClip}
          clipTitle={results.clips[editingClip].video_title_for_youtube_short || ''}
          onClose={() => setEditingClip(null)}
          onRerendered={handleClipRerendered}
        />
      )}
      {reframingClip !== null && results?.clips?.[reframingClip] && (
        <ReframeEditor
          jobId={jobId}
          clipIndex={reframingClip}
          clipTitle={results.clips[reframingClip].video_title_for_youtube_short || ''}
          onClose={() => setReframingClip(null)}
          onReframed={handleClipRerendered}
        />
      )}
    </div>
  );
}

export default App;
