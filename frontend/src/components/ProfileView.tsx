import React, { useEffect, useRef, useState } from 'react';
import { CheckCircle2, Plus, UserCheck, X } from 'lucide-react';
import { StudentProfile } from '../types';

const SENIORITY_OPTIONS = ['intern', 'new_grad', 'entry', 'mid', 'senior'] as const;
const EDU_LEVELS = [
  { value: 'high_school', label: 'High School' },
  { value: 'bachelor', label: 'Bachelor' },
  { value: 'master', label: 'Master' },
  { value: 'phd', label: 'PhD' },
] as const;

interface Props {
  profile: StudentProfile;
  profileId?: number | string;
  isDemoMode?: boolean;
  isLoaded?: boolean;
  error?: string | null;
  onSaveProfile: (updated: StudentProfile) => Promise<boolean> | boolean | void;
}

export const ProfileView: React.FC<Props> = ({
  profile,
  profileId = 1,
  isDemoMode = false,
  isLoaded = true,
  error = null,
  onSaveProfile,
}) => {
  const [draft, setDraft] = useState<StudentProfile>(profile);
  const [dirty, setDirty] = useState(false);
  const lastProfileIdRef = useRef<number | string>(profileId);

  const [skillInput, setSkillInput] = useState('');
  const [locInput, setLocInput] = useState('');
  const [kwInput, setKwInput] = useState('');
  const [authCountry, setAuthCountry] = useState('');
  const [authStatus, setAuthStatus] = useState('authorized');
  const [saving, setSaving] = useState(false);
  const [savedNotice, setSavedNotice] = useState(false);

  useEffect(() => {
    const idChanged = lastProfileIdRef.current !== profileId;
    if (idChanged) {
      lastProfileIdRef.current = profileId;
      setDraft(profile);
      setDirty(false);
      setSavedNotice(false);
    } else if (!dirty) {
      setDraft(profile);
    }
  }, [profile, profileId, dirty]);

  const patchDraft = (patch: Partial<StudentProfile>) => {
    setDirty(true);
    setSavedNotice(false);
    setDraft((prev) => ({ ...prev, ...patch }));
  };

  const addSkill = () => {
    const clean = skillInput.trim();
    if (clean && !draft.skills.includes(clean)) {
      patchDraft({ skills: [...draft.skills, clean] });
      setSkillInput('');
    }
  };

  const removeSkill = (skill: string) => {
    patchDraft({ skills: draft.skills.filter((s) => s !== skill) });
  };

  const addLocation = () => {
    const clean = locInput.trim();
    if (clean && !draft.preferredLocations.includes(clean)) {
      patchDraft({ preferredLocations: [...draft.preferredLocations, clean] });
      setLocInput('');
    }
  };

  const removeLocation = (loc: string) => {
    patchDraft({ preferredLocations: draft.preferredLocations.filter((l) => l !== loc) });
  };

  const addRoleKeyword = () => {
    const clean = kwInput.trim();
    const current = draft.roleKeywords ?? [];
    if (clean && !current.includes(clean)) {
      patchDraft({ roleKeywords: [...current, clean] });
      setKwInput('');
    }
  };

  const removeRoleKeyword = (kw: string) => {
    patchDraft({ roleKeywords: (draft.roleKeywords ?? []).filter((k) => k !== kw) });
  };

  const toggleSeniority = (level: string) => {
    const current = draft.seniorityTargets ?? [];
    if (current.includes(level)) {
      if (current.length <= 1) return; // API requires non-empty seniority list
      patchDraft({ seniorityTargets: current.filter((s) => s !== level) });
    } else {
      patchDraft({ seniorityTargets: [...current, level] });
    }
  };

  const addWorkAuth = () => {
    const code = authCountry.trim().toUpperCase();
    if (!code) return;
    patchDraft({
      workAuth: { ...(draft.workAuth ?? {}), [code]: authStatus.trim() || 'authorized' },
    });
    setAuthCountry('');
  };

  const removeWorkAuth = (code: string) => {
    const next = { ...(draft.workAuth ?? {}) };
    delete next[code];
    patchDraft({ workAuth: next });
  };

  const handleSave = async (e: React.FormEvent) => {
    e.preventDefault();
    const exp = Math.min(60, Math.max(0, Number(draft.experienceYears ?? 0) || 0));
    const sanitized: StudentProfile = {
      ...draft,
      name: draft.name.trim().slice(0, 80) || (isDemoMode ? 'Student' : ''),
      discipline: draft.discipline.trim().slice(0, 100),
      experienceYears: exp,
      cgpa: Math.min(10, Math.max(0, Number(draft.cgpa) || 0)),
      minStipendMonthlyInr: Math.max(0, Math.round(Number(draft.minStipendMonthlyInr) || 0)),
      seniorityTargets:
        draft.seniorityTargets && draft.seniorityTargets.length > 0
          ? draft.seniorityTargets
          : ['intern'],
    };
    setDraft(sanitized);
    setSaving(true);
    try {
      const ok = await onSaveProfile(sanitized);
      if (ok !== false) {
        setDirty(false);
        setSavedNotice(true);
        setTimeout(() => setSavedNotice(false), 3000);
      }
    } finally {
      setSaving(false);
    }
  };

  return (
    <form onSubmit={handleSave} className="panel" style={{ maxWidth: 880 }}>
      <div
        style={{
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'space-between',
          flexWrap: 'wrap',
          gap: 12,
          marginBottom: 18,
          paddingBottom: 14,
          borderBottom: '1px solid var(--border-hairline)',
        }}
      >
        <div>
          <h2 style={{ margin: 0, fontSize: 18, fontWeight: 700, display: 'flex', alignItems: 'center', gap: 8 }}>
            <UserCheck size={18} /> Candidate Eligibility Profile {draft.name ? `(${draft.name})` : ''}
          </h2>
          <p style={{ margin: '4px 0 0', fontSize: 13, color: 'var(--text-secondary)' }}>
            Saving updates the backend profile and search intent. Matching updates on the next run.
          </p>
        </div>
        <button type="submit" className="btn btn-primary" disabled={saving || (!isDemoMode && !isLoaded)}>
          {saving ? 'Saving...' : 'Save Profile'}
        </button>
      </div>

      {error && (
        <div className="banner banner-killed" style={{ marginBottom: 14 }}>
          <strong>Profile endpoint error:</strong> {error}
        </div>
      )}

      {!isLoaded && !error && (
        <div className="banner" style={{ marginBottom: 14 }}>
          No profile loaded from <code>/api/profiles</code> yet.
        </div>
      )}

      {savedNotice && (
        <div
          className="banner"
          style={{
            background: 'var(--status-emerald-bg)',
            border: '1px solid var(--status-emerald-border)',
            color: 'var(--status-emerald-fg)',
          }}
        >
          <span style={{ display: 'flex', alignItems: 'center', gap: 7, fontWeight: 600 }}>
            <CheckCircle2 size={16} /> Saved. Matching updates on the next run.
          </span>
        </div>
      )}

      <div className="form-grid">
        {isDemoMode && (
          <div className="field">
            <label>Student Name</label>
            <input
              value={draft.name}
              onChange={(e) => patchDraft({ name: e.target.value })}
            />
          </div>
        )}
        <div className="field">
          <label>Education Level</label>
          <select
            value={draft.degree || 'bachelor'}
            onChange={(e) => patchDraft({ degree: e.target.value })}
          >
            {isDemoMode ? (
              <>
                <option value="B.Tech">B.Tech</option>
                <option value="B.E.">B.E.</option>
                <option value="M.Tech">M.Tech</option>
                <option value="B.Sc">B.Sc</option>
                <option value="MCA">MCA</option>
              </>
            ) : (
              EDU_LEVELS.map((lv) => (
                <option key={lv.value} value={lv.value}>
                  {lv.label}
                </option>
              ))
            )}
          </select>
        </div>
        <div className="field">
          <label>Discipline / Field</label>
          <input
            value={draft.discipline}
            onChange={(e) => patchDraft({ discipline: e.target.value })}
          />
        </div>
        <div className="field">
          <label>Graduation Year</label>
          <input
            type="number"
            min={1990}
            max={2100}
            value={draft.graduationYear || ''}
            onChange={(e) =>
              patchDraft({ graduationYear: e.target.value ? Number(e.target.value) : 0 })
            }
          />
        </div>
        {!isDemoMode && (
          <div className="field">
            <label>Years of Experience</label>
            <input
              type="number"
              step="0.5"
              min="0"
              max="60"
              value={draft.experienceYears ?? 0}
              onChange={(e) => patchDraft({ experienceYears: Number(e.target.value) })}
            />
          </div>
        )}
        {isDemoMode && (
          <>
            <div className="field">
              <label>Current CGPA</label>
              <input
                type="number"
                step="0.1"
                min="0"
                max="10"
                value={draft.cgpa}
                onChange={(e) => patchDraft({ cgpa: Number(e.target.value) })}
              />
            </div>
            <div className="field">
              <label>Minimum Monthly Stipend (INR)</label>
              <input
                type="number"
                step="5000"
                value={draft.minStipendMonthlyInr}
                onChange={(e) =>
                  patchDraft({ minStipendMonthlyInr: Number(e.target.value) })
                }
              />
            </div>
          </>
        )}
      </div>

      {!isDemoMode && (
        <div style={{ display: 'flex', gap: 20, flexWrap: 'wrap', marginTop: 14 }}>
          <label style={{ display: 'inline-flex', alignItems: 'center', gap: 8, fontSize: 13.5, cursor: 'pointer' }}>
            <input
              type="checkbox"
              checked={Boolean(draft.currentlyEnrolled)}
              onChange={(e) => patchDraft({ currentlyEnrolled: e.target.checked })}
            />
            Currently enrolled
          </label>
          <label style={{ display: 'inline-flex', alignItems: 'center', gap: 8, fontSize: 13.5, cursor: 'pointer' }}>
            <input
              type="checkbox"
              checked={draft.remoteOk !== false}
              onChange={(e) => patchDraft({ remoteOk: e.target.checked })}
            />
            Open to remote roles
          </label>
        </div>
      )}

      {/* Seniority Targets (search_intent.seniority) */}
      {!isDemoMode && (
        <div style={{ marginTop: 18 }}>
          <label style={{ display: 'block', fontSize: 12, fontWeight: 600, color: 'var(--text-secondary)', marginBottom: 8 }}>
            Seniority Levels to Search (search_intent.seniority)
          </label>
          <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8 }}>
            {SENIORITY_OPTIONS.map((lvl) => {
              const active = (draft.seniorityTargets ?? []).includes(lvl);
              return (
                <button
                  key={lvl}
                  type="button"
                  onClick={() => toggleSeniority(lvl)}
                  className={active ? 'btn btn-primary' : 'btn btn-secondary'}
                  style={{ height: 30, padding: '0 12px', fontSize: 12.5 }}
                >
                  {lvl}
                </button>
              );
            })}
          </div>
        </div>
      )}

      {/* Role Keywords (search_intent.role_keywords) */}
      {!isDemoMode && (
        <div style={{ marginTop: 18 }}>
          <label style={{ display: 'block', fontSize: 12, fontWeight: 600, color: 'var(--text-secondary)', marginBottom: 8 }}>
            Role Keywords (e.g. analyst, finance, analytics, operations)
          </label>
          <div style={{ display: 'flex', flexWrap: 'wrap', gap: 7, marginBottom: 10 }}>
            {(draft.roleKeywords ?? []).map((kw) => (
              <span key={kw} className="skill-chip">
                {kw}
                <button type="button" onClick={() => removeRoleKeyword(kw)} aria-label={`Remove ${kw}`}>
                  <X size={13} />
                </button>
              </span>
            ))}
          </div>
          <div style={{ display: 'flex', gap: 8, maxWidth: 360 }}>
            <input
              value={kwInput}
              onChange={(e) => setKwInput(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === 'Enter') {
                  e.preventDefault();
                  addRoleKeyword();
                }
              }}
              placeholder="Add role keyword (e.g. analyst)"
              style={{
                flex: 1,
                height: 36,
                padding: '0 10px',
                borderRadius: 'var(--radius-sm)',
                border: '1px solid var(--border-strong)',
              }}
            />
            <button type="button" className="btn btn-secondary" onClick={addRoleKeyword}>
              <Plus size={14} /> Add
            </button>
          </div>
        </div>
      )}

      {/* Skills Editor */}
      <div style={{ marginTop: 18 }}>
        <label style={{ display: 'block', fontSize: 12, fontWeight: 600, color: 'var(--text-secondary)', marginBottom: 8 }}>
          Skills (profile.skills)
        </label>
        <div style={{ display: 'flex', flexWrap: 'wrap', gap: 7, marginBottom: 10 }}>
          {draft.skills.map((skill) => (
            <span key={skill} className="skill-chip">
              {skill}
              <button type="button" onClick={() => removeSkill(skill)} aria-label={`Remove ${skill}`}>
                <X size={13} />
              </button>
            </span>
          ))}
        </div>
        <div style={{ display: 'flex', gap: 8, maxWidth: 360 }}>
          <input
            value={skillInput}
            onChange={(e) => setSkillInput(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === 'Enter') {
                e.preventDefault();
                addSkill();
              }
            }}
            placeholder="Add skill (e.g. SQL, Python)"
            style={{
              flex: 1,
              height: 36,
              padding: '0 10px',
              borderRadius: 'var(--radius-sm)',
              border: '1px solid var(--border-strong)',
            }}
          />
          <button type="button" className="btn btn-secondary" onClick={addSkill}>
            <Plus size={14} /> Add
          </button>
        </div>
      </div>

      {/* Preferred Locations */}
      <div style={{ marginTop: 18 }}>
        <label style={{ display: 'block', fontSize: 12, fontWeight: 600, color: 'var(--text-secondary)', marginBottom: 8 }}>
          Preferred Locations (profile.preferred_locations &amp; search_intent.locations)
        </label>
        <div style={{ display: 'flex', flexWrap: 'wrap', gap: 7, marginBottom: 10 }}>
          {draft.preferredLocations.map((loc) => (
            <span key={loc} className="skill-chip">
              {loc}
              <button type="button" onClick={() => removeLocation(loc)} aria-label={`Remove ${loc}`}>
                <X size={13} />
              </button>
            </span>
          ))}
        </div>
        <div style={{ display: 'flex', gap: 8, maxWidth: 360 }}>
          <input
            value={locInput}
            onChange={(e) => setLocInput(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === 'Enter') {
                e.preventDefault();
                addLocation();
              }
            }}
            placeholder="Add city or Remote"
            style={{
              flex: 1,
              height: 36,
              padding: '0 10px',
              borderRadius: 'var(--radius-sm)',
              border: '1px solid var(--border-strong)',
            }}
          />
          <button type="button" className="btn btn-secondary" onClick={addLocation}>
            <Plus size={14} /> Add
          </button>
        </div>
      </div>

      {/* Work Authorization (profile.work_auth) */}
      {!isDemoMode && (
        <div style={{ marginTop: 18 }}>
          <label style={{ display: 'block', fontSize: 12, fontWeight: 600, color: 'var(--text-secondary)', marginBottom: 8 }}>
            Work Authorization (profile.work_auth)
          </label>
          <div style={{ display: 'flex', flexWrap: 'wrap', gap: 7, marginBottom: 10 }}>
            {Object.entries(draft.workAuth ?? {}).map(([code, status]) => (
              <span key={code} className="skill-chip">
                {code}: {status}
                <button type="button" onClick={() => removeWorkAuth(code)} aria-label={`Remove ${code}`}>
                  <X size={13} />
                </button>
              </span>
            ))}
          </div>
          <div style={{ display: 'flex', gap: 8, maxWidth: 440, flexWrap: 'wrap' }}>
            <input
              value={authCountry}
              onChange={(e) => setAuthCountry(e.target.value)}
              placeholder="Country (e.g. IN, US)"
              style={{
                width: 140,
                height: 36,
                padding: '0 10px',
                borderRadius: 'var(--radius-sm)',
                border: '1px solid var(--border-strong)',
              }}
            />
            <select
              value={authStatus}
              onChange={(e) => setAuthStatus(e.target.value)}
              style={{
                height: 36,
                padding: '0 10px',
                borderRadius: 'var(--radius-sm)',
                border: '1px solid var(--border-strong)',
              }}
            >
              <option value="authorized">authorized</option>
              <option value="need_visa">need_visa</option>
            </select>
            <button type="button" className="btn btn-secondary" onClick={addWorkAuth}>
              <Plus size={14} /> Add
            </button>
          </div>
        </div>
      )}

      {/* Consent toggle (demo only — not stored by backend API) */}
      {isDemoMode && (
        <div
          style={{
            marginTop: 20,
            paddingTop: 16,
            borderTop: '1px solid var(--border-hairline)',
            display: 'flex',
            alignItems: 'center',
            gap: 10,
          }}
        >
          <input
            id="draft-consent"
            type="checkbox"
            checked={draft.draftConsent}
            onChange={(e) => patchDraft({ draftConsent: e.target.checked })}
          />
          <label htmlFor="draft-consent" style={{ fontSize: 13.5, color: 'var(--text-secondary)' }}>
            Allow generating local application checklist &amp; cover-note drafts (never auto-submitted; user reviews and applies manually).
          </label>
        </div>
      )}
    </form>
  );
};
