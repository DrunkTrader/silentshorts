import React, { useState, useEffect } from 'react';
import { Key, Eye, EyeOff, Check } from 'lucide-react';

// Gemini key, plus the optional Twitch app (onTwitchSet) whose viewer clips
// rank a VOD's moments. All of it stays in this browser.
export default function KeyInput({ onKeySet, savedKey, note, twitchId = '', twitchSecret = '', onTwitchSet }) {
    const [key, setKey] = useState(savedKey || '');
    const [isVisible, setIsVisible] = useState(false);
    const [isSaved, setIsSaved] = useState(!!savedKey);
    const [tId, setTId] = useState(twitchId);
    const [tSecret, setTSecret] = useState(twitchSecret);
    const twitchSaved = tId === twitchId && tSecret === twitchSecret;

    useEffect(() => {
        if (savedKey) setKey(savedKey);
    }, [savedKey]);

    // An empty field clears a saved key (hosted users go back to the plan's key).
    const handleSave = () => {
        onKeySet(key.trim());
        setIsSaved(!!key.trim());
    };

    return (
        <div className="card p-4 sm:p-6 mb-8 animate-fade">
            <div className="flex items-center gap-3 mb-4">
                <div className="p-2 bg-paper3 rounded-input text-brass">
                    <Key size={18} />
                </div>
                <h2 className="font-display lowercase text-lg text-ink">Gemini API Key</h2>
            </div>
            {note && <p className="mb-3 text-xs text-muted">{note}</p>}

            <div className="flex flex-col sm:flex-row gap-3">
                <div className="relative sm:flex-1">
                    <input
                        type={isVisible ? "text" : "password"}
                        value={key}
                        onChange={(e) => {
                            setKey(e.target.value);
                            setIsSaved(false);
                        }}
                        aria-label="Gemini API key" placeholder="AIzaSy..."
                        className="input-field pr-12 font-mono"
                    />
                    <button
                        type="button"
                        onClick={() => setIsVisible(!isVisible)}
                        aria-label={isVisible ? 'hide key' : 'show key'}
                        aria-pressed={isVisible}
                        className="absolute right-1 top-1/2 -translate-y-1/2 p-2.5 text-muted hover:text-ink transition-colors"
                    >
                        {isVisible ? <EyeOff size={18} /> : <Eye size={18} />}
                    </button>
                </div>
                <button
                    onClick={handleSave}
                    disabled={isSaved || (!key && !savedKey)}
                    className={isSaved ? 'badge-ok px-4 cursor-default' : 'btn-primary'}
                >
                    {isSaved ? <><Check size={14} /> Ready</> : key ? 'Set Key' : 'Clear Key'}
                </button>
            </div>
            <p className="mt-3 text-xs text-muted">
                Your key is stored locally in your browser for convenience.
                <br />
                <a
                    href="https://aistudio.google.com/app/apikey"
                    target="_blank"
                    rel="noopener noreferrer"
                    className="text-brass hover:underline mt-1 inline-block"
                >
                    Get your free Gemini API Key here →
                </a>
            </p>

            {onTwitchSet && (
                <div className="mt-6 pt-4 border-t border-rule">
                    <h3 className="text-sm font-medium text-ink lowercase mb-1">Twitch app (optional)</h3>
                    <p className="text-xs text-muted mb-3">
                        Lets a Twitch VOD use its viewers' clips to rank moments. Stored only in your browser.
                    </p>
                    <div className="flex flex-col sm:flex-row gap-3">
                        <input
                            type="password"
                            value={tId}
                            onChange={(e) => setTId(e.target.value.trim())}
                            aria-label="Twitch client ID" placeholder="Client ID"
                            className="input-field font-mono sm:flex-1"
                        />
                        <input
                            type="password"
                            value={tSecret}
                            onChange={(e) => setTSecret(e.target.value.trim())}
                            aria-label="Twitch client secret" placeholder="Client secret"
                            className="input-field font-mono sm:flex-1"
                        />
                        <button
                            onClick={() => onTwitchSet(tId, tSecret)}
                            disabled={twitchSaved}
                            className={twitchSaved && twitchId ? 'badge-ok px-4 cursor-default' : 'btn-primary'}
                        >
                            {twitchSaved && twitchId ? <><Check size={14} /> Saved</> : 'Save'}
                        </button>
                    </div>
                </div>
            )}
        </div>
    );
}
