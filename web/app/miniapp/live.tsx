'use client';

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import catalog from '../../../src/tg_vacancy_bot/data/it_roles.v1.json';
import bridgeCatalog from '../../../src/tg_vacancy_bot/data/it_roles.v3.json';
import MotionPresence from './motion-presence';
import { usePanelFocus } from '../../lib/use-panel-focus';
import OrbitMark, { CandidateLoading } from './orbit-mark';
import { startVisiblePoll } from '../../lib/visible-poll';
import {
  CandidateApi,
  type CandidateMe,
  type CandidateProfile,
  type CandidateRun,
  type CandidateTemplate,
  type CandidateVacancy,
  type ProfilePayload,
  type FeedFilters,
} from '../../lib/candidate-api';

async function withTimeout<T>(operation: Promise<T>): Promise<T> {
  let timer: ReturnType<typeof setTimeout> | undefined;
  try {
    return await Promise.race([
      operation,
      new Promise<never>((_, reject) => { timer = setTimeout(() => reject(new Error('timeout')), 10000); }),
    ]);
  } finally {
    if (timer) clearTimeout(timer);
  }
}

type Screen = 'feed' | 'saved' | 'profiles' | 'premium';
type Bucket = 'all' | 'new' | 'older' | 'undated';
type TelegramBackButton = { show: () => void; hide: () => void; onClick: (callback: () => void) => void; offClick: (callback: () => void) => void };
const activeProfile = (identity: CandidateMe | null): CandidateProfile | null =>
  identity && (identity.profile_state === undefined || identity.profile_state === 'single')
    ? identity.profiles.find(profile => profile.profile_id === identity.active_profile_id) ?? null
    : null;
type Editor = { profile_id?: string; version?: number; name: string; direction_id: string; role_id: string; stacks: string[]; grades: string[]; formats: string[]; geography: string[]; vacancyLanguages: string[]; skills: string; excluded: string; delivery: 'immediate' | 'hourly' | 'manual' };

const catalogDirections = (source: typeof catalog) => source.directions.map(direction => ({
  id: direction.id,
  label: direction.label,
  roles: direction.specializations.flatMap(s => s.roles.map(role => ({ id: role.id, label: role.label, stacks: role.stacks }))),
}));
const allDirections = catalogDirections(catalog);
const bridgeDirections = catalogDirections(bridgeCatalog);
const navigation: { id: Screen; label: string; icon: string }[] = [
  { id: 'feed', label: 'Лента вакансий', icon: '▦' },
  { id: 'saved', label: 'Сохранённые', icon: '♧' },
  { id: 'profiles', label: 'Мои профили', icon: '♙' },
  { id: 'premium', label: 'Premium поиск', icon: '✦' },
];
const deliveryLabels = { immediate: 'Сразу', hourly: 'Раз в час', manual: 'Только вручную' };
const filterOptions = { formats: [{value:'remote',label:'Удалённо'},{value:'hybrid',label:'Гибрид'},{value:'office',label:'Офис'}], geography: [{value:'russia',label:'Россия'},{value:'europe',label:'Европа'},{value:'usa',label:'США'},{value:'cis',label:'СНГ кроме России'},{value:'asia',label:'Азия'}], vacancyLanguages: [{value:'ru',label:'Русский'},{value:'en',label:'Английский'},{value:'other',label:'Другой'}] };
const grades = ['Intern', 'Junior', 'Middle', 'Senior', 'Staff', 'Lead', 'Head'];
const languageIds = new Set(['go', 'python', 'java', 'cpp', 'csharp', 'rust', 'php', 'javascript', 'typescript', 'nodejs', 'kotlin', 'swift', 'bsl', 'sql']);
const stackLabels: Record<string, string> = { go: 'Go', python: 'Python', java: 'Java', cpp: 'C++', csharp: 'C#', rust: 'Rust', php: 'PHP', javascript: 'JavaScript', typescript: 'TypeScript', nodejs: 'Node.js', kotlin: 'Kotlin', swift: 'Swift', bsl: '1С (BSL)', sql: 'SQL', postgresql: 'PostgreSQL', api: 'API', react: 'React', vue: 'Vue', llm: 'LLM', rag: 'RAG', agents: 'AI agents', embeddings: 'Embeddings', evaluation: 'Evaluation', langchain: 'LangChain', pytorch: 'PyTorch', mlops: 'MLOps', mlflow: 'MLflow', kubernetes: 'Kubernetes', docker: 'Docker' };
const stackLabel = (value: string) => stackLabels[value] ?? value.replaceAll('_', ' ');
const skillExamples: Record<string, string> = { ai_engineer: 'LLM, evaluation, PyTorch', applied_ai_engineer: 'RAG, agents, embeddings', mlops_engineer: 'MLflow, Kubernetes, Docker' };
const premiumReasons: Record<string, string> = {
  premium_required: 'Для поиска нужен Telegram Premium.',
  telegram_auth_required: 'Требуется повторная авторизация Telegram.',
  free_quota_exhausted: 'Бесплатная квота Telegram исчерпана.',
  premium_busy: 'Другой Premium-поиск уже выполняется.',
  telegram_or_search_failure: 'Telegram не выполнил поиск.',
  time_limit_reached: 'Поиск остановлен по лимиту времени; найденные вакансии сохранены.',
  no_recent_candidates: 'По этой роли свежих сообщений не найдено.',
  llm_failed: 'Не удалось завершить анализ вакансий.',
  llm_quota_exhausted: 'Дневной лимит анализа вакансий исчерпан. Попробуй после обновления лимита в 00:00 UTC.',
  disabled: 'Поиск временно недоступен.',
  premium_search_failed: 'Поиск завершился с ошибкой.',
};
const premiumPhases: Record<string, string> = { quota_check: 'Проверка квоты', collecting: 'Загрузка сообщений', searching: 'Поиск сообщений', analyzing: 'Анализ вакансий', flood_wait: 'Ожидание Telegram', llm_retry: 'Повтор анализа' };
const initialEditor = (): Editor => ({ name: '', direction_id: 'development', role_id: '', stacks: [], grades: [], formats: [], geography: [], vacancyLanguages: [], skills: '', excluded: '', delivery: 'immediate' });
const directionLabel = (id: string) => [...allDirections, ...bridgeDirections].find(d => d.id === id)?.label ?? 'Направление';
const roleLabel = (id: string) => [...allDirections, ...bridgeDirections].flatMap(d => d.roles).find(r => r.id === id)?.label ?? 'Роль не выбрана';
const formatDate = (value: string | null) => {
  if (!value) return 'Без даты';
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? 'Без даты' : date.toLocaleDateString('ru-RU', { day: 'numeric', month: 'short' });
};
const editorFrom = (profile: CandidateProfile): Editor => ({
  profile_id: profile.profile_id,
  version: profile.version,
  name: profile.name,
  direction_id: profile.direction_id,
  role_id: profile.role_id,
  stacks: profile.preferences.stacks?.length ? profile.preferences.stacks : profile.preferences.primary_language ? [profile.preferences.primary_language] : [],
  grades: profile.preferences.seniority ?? [],
  formats: profile.preferences.candidate_filter_version === 1 ? profile.preferences.formats ?? [] : [],
  geography: profile.preferences.candidate_filter_version === 1 ? profile.preferences.geography ?? [] : [],
  vacancyLanguages: profile.preferences.candidate_filter_version === 1 ? profile.preferences.vacancy_languages ?? [] : [],
  skills: (profile.preferences.required_skills ?? []).join(', '),
  excluded: (profile.preferences.excluded_skills ?? []).join(', '),
  delivery: profile.preferences.delivery_mode ?? 'immediate',
});
const profilePayload = (editor: Editor): ProfilePayload => ({
  name: editor.name.trim(),
  direction_id: editor.direction_id,
  role_id: editor.role_id,
  seniority: editor.grades,
  formats: editor.formats,
  geography: editor.geography,
  vacancy_languages: editor.vacancyLanguages,
  stacks: editor.stacks,
  required_skills: editor.skills.split(',').map(s => s.trim()).filter(Boolean),
  excluded_skills: editor.excluded.split(',').map(s => s.trim()).filter(Boolean),
  delivery_mode: editor.delivery,
});

const glyphPaths: Record<string, React.ReactNode> = {
  '▦': <><rect x="3" y="3" width="7" height="7" rx="1.5"/><rect x="14" y="3" width="7" height="7" rx="1.5"/><rect x="3" y="14" width="7" height="7" rx="1.5"/><rect x="14" y="14" width="7" height="7" rx="1.5"/></>,
  '♧': <path d="M6 4.75A1.75 1.75 0 0 1 7.75 3h8.5A1.75 1.75 0 0 1 18 4.75V21l-6-4-6 4z"/>,
  '♙': <><circle cx="12" cy="8" r="4"/><path d="M4.5 20a7.5 7.5 0 0 1 15 0"/></>,
  '✦': <><path d="m12 2 1.9 6.1L20 10l-6.1 1.9L12 18l-1.9-6.1L4 10l6.1-1.9z"/><path d="m19 17 .6 1.4L21 19l-1.4.6L19 21l-.6-1.4L17 19l1.4-.6z"/></>,
  '›': <path d="m9 18 6-6-6-6"/>,
  '→': <path d="M5 12h14m-6-6 6 6-6 6"/>,
  '☾': <path d="M20.3 15.7A8.5 8.5 0 0 1 8.3 3.7 8.5 8.5 0 1 0 20.3 15.7Z"/>,
  '☀': <><circle cx="12" cy="12" r="4"/><path d="M12 2v2m0 16v2M4.93 4.93l1.42 1.42m11.3 11.3 1.42 1.42M2 12h2m16 0h2M4.93 19.07l1.42-1.42m11.3-11.3 1.42-1.42"/></>,
  '☰': <path d="M4 7h16M4 12h16M4 17h16"/>,
  '⌕': <><circle cx="10.8" cy="10.8" r="6.8"/><path d="m16 16 4.5 4.5"/></>,
  'ⓘ': <><circle cx="12" cy="12" r="9"/><path d="M12 11v5m0-8h.01"/></>,
  '↻': <><path d="M20 11a8 8 0 0 0-14.6-4.4L3 9m0-6v6h6"/><path d="M4 13a8 8 0 0 0 14.6 4.4L21 15m0 6v-6h-6"/></>,
  '＋': <path d="M12 5v14M5 12h14"/>,
  '✎': <><path d="M4 16.5V20h3.5L19 8.5 15.5 5 4 16.5Z"/><path d="m13.5 7 3.5 3.5"/></>,
  '☆': <path d="m12 3 2.7 5.5 6.1.9-4.4 4.3 1 6.1-5.4-2.9-5.4 2.9 1-6.1-4.4-4.3 6.1-.9L12 3Z"/>,
  '★': <path fill="currentColor" d="m12 3 2.7 5.5 6.1.9-4.4 4.3 1 6.1-5.4-2.9-5.4 2.9 1-6.1-4.4-4.3 6.1-.9L12 3Z"/>,
  '×': <path d="m6 6 12 12M18 6 6 18"/>,
  '↗': <><path d="M14 5h5v5"/><path d="m19 5-9 9"/><path d="M18 13v5a1 1 0 0 1-1 1H6a1 1 0 0 1-1-1V7a1 1 0 0 1 1-1h5"/></>,
  '←': <><path d="M19 12H5"/><path d="m12 19-7-7 7-7"/></>,
};

function Glyph({ children, size = 19 }: { children: string; size?: number }) {
  return <svg aria-hidden="true" className="ma-live-glyph" width={size} height={size} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round">{glyphPaths[children]}</svg>;
}

function MultiSelect({ label, options, selected, onChange, open, onToggle }: {
  label: string;
  options: { value: string; label: string }[];
  selected: string[];
  onChange: (values: string[]) => void;
  open: boolean;
  onToggle: () => void;
}) {
  const summary = selected.length
    ? selected.map(value => options.find(option => option.value === value)?.label ?? stackLabel(value)).join(', ')
    : label === 'Грейды' ? 'Любой грейд' : label === 'Стек' ? 'Любой стек' : 'Без ограничений';
  return <div className="ma-field ma-multi-field">
    <span>{label}</span>
    <button type="button" className="ma-multi-trigger" aria-label={label} aria-expanded={open} onClick={onToggle}>
      <span>{summary}</span><span className="ma-multi-chevron"><Glyph size={16}>›</Glyph></span>
    </button>
    {open && <div className="ma-multi-panel" role="group" aria-label={label}>
      <button type="button" className="ma-multi-clear" onClick={() => onChange([])}>Без ограничений</button>
      {options.map(option => <label className="ma-multi-option" key={option.value}>
        <input type="checkbox" checked={selected.includes(option.value)} onChange={() => onChange(selected.includes(option.value) ? selected.filter(value => value !== option.value) : [...selected, option.value])}/>
        <span>{option.label}</span>
      </label>)}
    </div>}
  </div>;
}

function SaveStar() {
  return <span className="ma-save-star" aria-hidden="true">
    <span><Glyph>☆</Glyph></span><span className="ma-save-fill"><Glyph>★</Glyph></span>
  </span>;
}

function knownVacancyValue(value: string | null | undefined): value is string {
  return !!value?.trim() && !['не указано', 'не указана', '—', '-'].includes(value.trim().toLocaleLowerCase('ru'));
}

function VacancyFacts({ item, className }: { item: CandidateVacancy; className: string }) {
  const facts = [item.grade, item.format, item.location, item.salary].filter(knownVacancyValue);
  return facts.length > 0 && <ul className={className}>{facts.map((value, index) => <li key={index}>{value}</li>)}</ul>;
}

function VacancyDescription({ item, sourceText, sourceLoading, titleId }: {
  item: CandidateVacancy; sourceText: string | null; sourceLoading: boolean; titleId?: string;
}) {
  return <>
    <h2 id={titleId}>{item.title}</h2>
    {knownVacancyValue(item.company) && <p className="ma-details-company">{item.company}</p>}
    <VacancyFacts item={item} className="ma-details-facts"/>
    {item.tags.length > 0 && <section className="ma-detail-skills"><h3>Навыки</h3><div className="ma-tags">{item.tags.map(tag => <span key={tag}>{tag}</span>)}</div></section>}
    {knownVacancyValue(item.summary) && <section><h3>Краткое описание</h3><p>{item.summary}</p></section>}
    <section className="ma-original-post"><h3>Оригинальный текст</h3><p className="ma-source-text" aria-busy={sourceLoading}>{sourceLoading ? 'Загружаем текст источника…' : sourceText || 'Оригинальный текст недоступен.'}</p></section>
  </>;
}

function VacancyCard({ item, premium = false, id, selected, busy, onSelect, onSave }: {
  item: CandidateVacancy; premium?: boolean; id?: string; selected: boolean; busy: boolean;
  onSelect: (item: CandidateVacancy) => void; onSave: (item: CandidateVacancy, premium: boolean) => Promise<void>;
}) {
  const isSelected = selected && !premium;
  const saveLabel = item.saved ? 'Убрать из сохранённых' : 'Сохранить вакансию';
  return <article id={id} className={`ma-vacancy ${isSelected ? 'is-selected' : ''}`} data-selected={isSelected || undefined} onClick={event => { if (!(event.target as HTMLElement).closest('button,a,input,select')) onSelect(item); }}>
    <button className="ma-vacancy-title" type="button" aria-pressed={isSelected} onClick={() => onSelect(item)}>{item.title}</button>
    {(knownVacancyValue(item.company) || knownVacancyValue(item.published_at)) && <div className="ma-vacancy-identity">
      {knownVacancyValue(item.company) && <span>{item.company}</span>}
      {knownVacancyValue(item.published_at) && <span className="ma-vacancy-age">{formatDate(item.published_at)}</span>}
    </div>}
    <button className={`ma-icon-button ma-save-button ${item.saved ? 'is-saved' : ''}`} type="button" aria-label={saveLabel} title={saveLabel} disabled={busy} onClick={() => void onSave(item, premium)}><SaveStar/></button>
    <VacancyFacts item={item} className="ma-vacancy-meta"/>
    {knownVacancyValue(item.summary) && <p className="ma-vacancy-summary">{item.summary}</p>}
    {item.tags.length > 0 && <div className="ma-tags">{item.tags.map(tag => <span key={tag}>{tag}</span>)}</div>}
  </article>;
}

export default function LiveMiniapp({ initData, csrfToken = '', onLogout, theme, onToggleTheme }: {
  initData: string; csrfToken?: string; onLogout?: () => void; theme: 'light' | 'dark'; onToggleTheme: () => void;
}) {
  const api = useMemo(() => new CandidateApi(initData, csrfToken), [initData, csrfToken]);
  const [me, setMe] = useState<CandidateMe | null>(null);
  const [feed, setFeed] = useState<CandidateVacancy[]>([]);
  const [feedTotal, setFeedTotal] = useState(0);
  const [feedProgress, setFeedProgress] = useState({ processed: 0, total: 0 });
  const [feedTotalIsFinal, setFeedTotalIsFinal] = useState(true);
  const [feedNextCursor, setFeedNextCursor] = useState<string | null>(null);
  const [feedState, setFeedState] = useState<'ready' | 'updating' | 'error'>('updating');
  const feedContext = useRef<{ id: string; version: number; generation: number } | null>(null);
  const feedRequest = useRef(0);
  const feedBlocked = useRef(false);
  const feedNeedsSync = useRef(false);
  const feedRetry = useRef<ReturnType<typeof setTimeout> | null>(null);
  const [saved, setSaved] = useState<CandidateVacancy[]>([]);
  const [templates, setTemplates] = useState<CandidateTemplate[]>([]);
  const [selectedTemplate, setSelectedTemplate] = useState('');
  const [run, setRun] = useState<CandidateRun | null>(null);
  const selectedRunId = useRef<string | null>(null);
  const resultsRequest = useRef(0);
  const [runs, setRuns] = useState<CandidateRun[]>([]);
  const [results, setResults] = useState<CandidateVacancy[]>([]);
  const [olderDays, setOlderDays] = useState(7);
  const [maxOlderDays, setMaxOlderDays] = useState(30);
  const [screen, setScreen] = useState<Screen>('feed');
  const [bucket, setBucket] = useState<Bucket>('all');
  const [query, setQuery] = useState('');
  const [feedFilters, setFeedFilters] = useState<FeedFilters>({ formats: [], geography: [], vacancyLanguages: [] });
  const selectedFeedOptions = useRef<{ bucket: Bucket; filters: FeedFilters }>({ bucket: 'all', filters: { formats: [], geography: [], vacancyLanguages: [] } });
  const [draftFilters, setDraftFilters] = useState<FeedFilters>({ formats: [], geography: [], vacancyLanguages: [] });
  const [filtersOpen, setFiltersOpen] = useState(false);
  const [openFeedMulti, setOpenFeedMulti] = useState<keyof FeedFilters | null>(null);
  const [editor, setEditor] = useState<Editor | null>(null);
  const [openMulti, setOpenMulti] = useState<'stacks' | 'grades' | 'formats' | 'geography' | 'vacancyLanguages' | null>(null);
  const [selected, setSelected] = useState<CandidateVacancy | null>(null);
  const detailsRef = useRef<HTMLElement | null>(null);
  const filtersRef = useRef<HTMLElement>(null);
  const editorRef = useRef<HTMLElement>(null);
  const vacancyDialogRef = useRef<HTMLElement>(null);
  const [compactFilters, setCompactFilters] = useState(false);
  const [wideLayout, setWideLayout] = useState(false);
  const [source, setSource] = useState<{ vacancyId: string; text: string | null } | null>(null);
  const sourceVacancyId = selected?.id ? null : selected?.vacancy_id ?? null;
  const sourceLoading = sourceVacancyId !== null && source?.vacancyId !== sourceVacancyId;
  const sourceText = source?.vacancyId === sourceVacancyId ? source.text : null;
  useEffect(() => {
    if (!sourceVacancyId) return;
    let current = true;
    const settle = (text: string | null) => {
      if (current) setSource({ vacancyId: sourceVacancyId, text });
    };
    void api.vacancyText(sourceVacancyId).then(result => settle(result.text), () => settle(null));
    return () => { current = false; };
  }, [api, sourceVacancyId]);
  const [mobileMenu, setMobileMenu] = useState(false);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [toast, setToast] = useState('');
  const directions = me?.ai_engineering_enabled ? allDirections : bridgeDirections;
  const currentEditorProfile = me?.profiles.find(profile => profile.profile_id === editor?.profile_id);
  const editorDirections = directions.map(direction => {
    if (!currentEditorProfile || direction.id !== currentEditorProfile.direction_id || direction.roles.some(role => role.id === currentEditorProfile.role_id)) return direction;
    const hidden = allDirections.find(item => item.id === direction.id)?.roles.find(role => role.id === currentEditorProfile.role_id);
    return hidden ? { ...direction, roles: [...direction.roles, hidden] } : direction;
  });
  if (currentEditorProfile && !editorDirections.some(direction => direction.id === currentEditorProfile.direction_id)) {
    const hidden = allDirections.find(direction => direction.id === currentEditorProfile.direction_id);
    const role = hidden?.roles.find(item => item.id === currentEditorProfile.role_id);
    if (hidden && role) editorDirections.push({ ...hidden, roles: [role] });
  }
  const active = activeProfile(me);
  const editorRole = editorDirections.flatMap(direction => direction.roles).find(role => role.id === editor?.role_id);
  const allRoleStacks = editorRole?.stacks ?? [];
  const languageStacks = allRoleStacks.filter(stack => languageIds.has(stack));
  const editorStacks = editor?.direction_id === 'development' && languageStacks.length ? languageStacks : allRoleStacks;
  const stackOptions = editorStacks.map(value => ({ value, label: stackLabel(value) }));

  const report = (reason: unknown) => setError(reason instanceof Error ? reason.message : 'Не удалось загрузить данные');
  const showToast = (message: string) => setToast(message);

  const clearFeed = useCallback((profile: CandidateProfile | null) => {
    if (feedRetry.current) clearTimeout(feedRetry.current);
    feedRequest.current += 1;
    feedNeedsSync.current = false;
    feedContext.current = profile ? { id: profile.profile_id, version: profile.version, generation: (feedContext.current?.generation ?? 0) + 1 } : null;
    setFeed([]);
    setFeedTotal(0);
    setFeedProgress({ processed: 0, total: 0 });
    setFeedTotalIsFinal(true);
    setFeedNextCursor(null);
    setFeedState(profile ? 'updating' : 'ready');
    setSelected(null);
  }, []);
  const refreshFeed = useCallback(async (nextBucket: Bucket = bucket, filters: FeedFilters = feedFilters, offset = 0, cursor: string | null = null) => {
    if (feedRetry.current) { clearTimeout(feedRetry.current); feedRetry.current = null; }
    if (feedBlocked.current || feedNeedsSync.current) return;
    const context = feedContext.current;
    if (!context) { setFeed([]); setFeedTotal(0); setFeedNextCursor(null); setFeedState('ready'); return; }
    const request = ++feedRequest.current;
    const fail = (message: string) => {
      if (feedContext.current !== context || request !== feedRequest.current || feedBlocked.current) return;
      feedNeedsSync.current = true;
      setFeed([]);
      setFeedTotal(0);
      setFeedNextCursor(null);
      setSelected(null);
      setFeedState('error');
      setError(`${message} Нажмите «Обновить вакансии», чтобы повторить.`);
    };
    let data;
    try {
      data = await withTimeout(api.feed(nextBucket, offset, 5, filters, cursor));
    } catch {
      fail('Не удалось обновить вакансии.');
      return;
    }
    if (feedContext.current !== context || request !== feedRequest.current) return;
    const valid = (data.profile_id === undefined || data.profile_id === context.id)
      && (data.profile_version === undefined || data.profile_version === context.version)
      && (data.state === undefined || ['ready', 'updating', 'error'].includes(data.state))
      && (data.offset === undefined || data.offset === offset)
      && (data.limit === undefined || data.limit === 5)
      && (data.cursor === undefined || data.cursor === cursor)
      && Array.isArray(data.items) && typeof data.total === 'number';
    if (!valid) {
      setFeed([]);
      setFeedTotal(0);
      setFeedNextCursor(null);
      setFeedState('updating');
      const profileMismatch = (data.profile_id !== undefined && data.profile_id !== context.id)
        || (data.profile_version !== undefined && data.profile_version !== context.version);
      if (profileMismatch) {
        try {
          const identity = await withTimeout(api.me());
          if (feedContext.current !== context || request !== feedRequest.current || feedBlocked.current) return;
          const profile = activeProfile(identity);
          setMe(identity);
          if (!profile || profile.profile_id !== context.id || profile.version !== context.version) {
            clearFeed(profile);
            if (profile) await refreshFeed(nextBucket, filters);
            return;
          }
        } catch {
          fail('Не удалось обновить профиль.');
          return;
        }
      }
      if (feedRetry.current) clearTimeout(feedRetry.current);
      feedRetry.current = setTimeout(() => { void refreshFeed(nextBucket, filters).catch(report); }, 1200);
      return;
    }
    if (data.state === 'error') {
      fail(data.error_reason === 'database_unavailable'
        ? 'Не удалось прочитать реестр вакансий.'
        : 'Не удалось подготовить совпадения профиля.');
      return;
    }
    setFeed(current => offset || cursor ? [...current, ...data.items] : data.items);
    setFeedTotal(data.total);
    setFeedProgress(data.progress ?? { processed: 0, total: 0 });
    setFeedTotalIsFinal(data.total_is_final ?? data.state !== 'updating');
    setFeedNextCursor(data.next_cursor ?? null);
    setFeedState(data.state ?? 'ready');
    if (data.state === 'updating') {
      feedRetry.current = setTimeout(() => { void refreshFeed(nextBucket, filters).catch(report); }, 1200);
    }
  }, [api, bucket, feedFilters, clearFeed]);
  const refreshSaved = useCallback(async () => setSaved((await api.saved()).items), [api]);
  const refreshTemplates = useCallback(async () => {
    const data = await api.templates();
    setTemplates(data.items);
    setSelectedTemplate(current => data.items.some(item => item.id === current) ? current : data.items[0]?.id ?? '');
  }, [api]);
  const refreshMe = useCallback(async () => {
    const identity = await api.me();
    const profile = activeProfile(identity);
    if (profile && (feedContext.current?.id !== profile.profile_id || feedContext.current.version !== profile.version)) clearFeed(profile);
    if (!profile) clearFeed(null);
    setMe(identity);
    return identity;
  }, [api, clearFeed]);
  const syncFeedProfile = useCallback(async () => {
    if (feedBlocked.current) return;
    if (feedRetry.current) { clearTimeout(feedRetry.current); feedRetry.current = null; }
    const context = feedContext.current;
    const request = ++feedRequest.current;
    feedNeedsSync.current = true;
    setError('');
    setFeed([]);
    setFeedTotal(0);
    setFeedState('updating');
    setSelected(null);
    try {
      const identity = await withTimeout(api.me());
      if (feedContext.current !== context || request !== feedRequest.current || feedBlocked.current) return;
      const profile = activeProfile(identity);
      setMe(identity);
      clearFeed(profile);
      if (profile) await refreshFeed(selectedFeedOptions.current.bucket, selectedFeedOptions.current.filters);
    } catch {
      if (feedContext.current !== context || request !== feedRequest.current || feedBlocked.current) return;
      setFeedState('error');
      setError('Не удалось обновить профиль. Нажмите «Обновить вакансии», чтобы повторить.');
    }
  }, [api, clearFeed, refreshFeed]);

  useEffect(() => {
    if (loading) return;
    const syncWhenVisible = () => {
      if (document.visibilityState === 'visible') void syncFeedProfile().catch(report);
    };
    window.addEventListener('focus', syncWhenVisible);
    document.addEventListener('visibilitychange', syncWhenVisible);
    return () => {
      window.removeEventListener('focus', syncWhenVisible);
      document.removeEventListener('visibilitychange', syncWhenVisible);
    };
  }, [loading, syncFeedProfile]);

  const refreshRun = useCallback(async (id: string) => {
    const request = ++resultsRequest.current;
    const [nextRun, nextResults] = await Promise.all([api.run(id), api.results(id)]);
    if (selectedRunId.current !== id || resultsRequest.current !== request) return;
    setRun(nextRun);
    setRuns(current => [nextRun, ...current.filter(item => item.id !== nextRun.id)]);
    setResults(nextResults.items);
  }, [api]);
  const refreshRuns = useCallback(async () => {
    const data = await api.runs();
    setRuns(data.items);
    setRun(current => current ? data.items.find(item => item.id === current.id) ?? current : data.items.find(item => item.id === selectedRunId.current) ?? null);
  }, [api]);
  const hasActiveRun = runs.some(item => ['queued', 'running'].includes(item.status));

  useEffect(() => {
    let cancelled = false;
    Promise.all([api.me(), api.saved(), api.templates(), api.runs(), api.feedSettings()])
      .then(async ([identity, archive, availableTemplates, runs, settings]) => {
        if (cancelled) return;
        const profile = activeProfile(identity);
        clearFeed(profile);
        setMe(identity);
        setSaved(archive.items);
        setTemplates(availableTemplates.items);
        setSelectedTemplate(availableTemplates.items[0]?.id ?? '');
        setRuns(runs.items);
        selectedRunId.current = runs.items[0]?.id ?? null;
        setRun(runs.items[0] ?? null);
        setOlderDays(settings.older_days);
        setMaxOlderDays(settings.max_older_days);
        setLoading(false);
        if (profile) await refreshFeed('all');
      })
      .catch(reason => { if (!cancelled) { report(reason); setLoading(false); } });
    return () => { cancelled = true; selectedRunId.current = null; resultsRequest.current += 1; if (feedRetry.current) clearTimeout(feedRetry.current); feedRequest.current += 1; };
  }, [api, clearFeed]);

  useEffect(() => {
    if (!run?.id) return;
    const id = run.id;
    const request = ++resultsRequest.current;
    void api.results(id).then(data => { if (selectedRunId.current === id && resultsRequest.current === request) setResults(data.items); }).catch(reason => { if (selectedRunId.current === id && resultsRequest.current === request) report(reason); });
    if (!['queued', 'running'].includes(run.status)) return;
    return startVisiblePoll(() => refreshRun(run.id).catch(report), 10000);
  }, [api, run?.id, run?.status, refreshRun]);
  useEffect(() => {
    if (!hasActiveRun) return;
    return startVisiblePoll(() => refreshRuns().catch(report), 15000);
  }, [hasActiveRun, refreshRuns]);
  useEffect(() => { if (!toast) return; const timer = window.setTimeout(() => setToast(''), 3000); return () => window.clearTimeout(timer); }, [toast]);
  useEffect(() => {
    if (me?.profiles.length === 0 && !editor) {
      setScreen('profiles');
      setEditor(initialEditor());
    }
  }, [me, editor]);
  useEffect(() => {
    const update = () => { setWideLayout(window.innerWidth > 1100); setCompactFilters(window.innerWidth <= 700); };
    update();
    window.addEventListener('resize', update);
    return () => window.removeEventListener('resize', update);
  }, []);
  useEffect(() => {
    const telegramWindow = window as typeof window & { Telegram?: { WebApp?: { BackButton?: TelegramBackButton } } };
    const bridge = telegramWindow.Telegram?.WebApp?.BackButton;
    if (!bridge) return;
    const onBack = () => {
      if (selected && !wideLayout) setSelected(null);
      else if (filtersOpen) setFiltersOpen(false);
      else if (screen !== 'feed') setScreen('feed');
    };
    if (selected && !wideLayout || filtersOpen || screen !== 'feed') {
      bridge.show();
      bridge.onClick(onBack);
    } else bridge.hide();
    return () => bridge.offClick(onBack);
  }, [selected?.vacancy_id, selected?.id, wideLayout, filtersOpen, screen]);
  const closeDetails = useCallback(() => setSelected(null), []);
  const closeFilters = useCallback(() => { setFiltersOpen(false); setOpenFeedMulti(null); }, []);
  const closeEditor = useCallback(() => setEditor(null), []);
  usePanelFocus(detailsRef, !!selected && screen === 'feed' && !wideLayout, closeDetails);
  usePanelFocus(filtersRef, filtersOpen, closeFilters, compactFilters);
  usePanelFocus(editorRef, !!editor, me?.profiles.length ? closeEditor : undefined);
  usePanelFocus(vacancyDialogRef, !!selected && screen !== 'feed', closeDetails);

  const openScreen = (next: Screen) => {
    if (next !== screen) {
      setSelected(null);
      setFiltersOpen(false);
      setOpenFeedMulti(null);
    }
    setScreen(next);
    setMobileMenu(false);
    setError('');
    if (next === 'saved') void refreshSaved().catch(report);
    if (next === 'premium') void refreshTemplates().catch(report);
    if (typeof window.scrollTo === 'function' && !navigator.userAgent.includes('jsdom')) window.scrollTo({ top: 0, behavior: 'instant' });
  };
  const chooseBucket = (next: Bucket) => {
    selectedFeedOptions.current.bucket = next;
    setBucket(next);
    if (feedNeedsSync.current) return;
    setError('');
    setFeed([]);
    setFeedTotal(0);
    setSelected(null);
    setFeedState('updating');
    void refreshFeed(next).catch(report);
  };
  const updateOlderDays = async (days: number) => {
    try {
      const settings = await api.setOlderDays(days);
      setOlderDays(settings.older_days);
      await refreshFeed('older');
    } catch (reason) { report(reason); }
  };
  const saveProfile = async () => {
    if (!editor?.name.trim() || !editor.role_id) { showToast('Укажите название профиля и роль'); return; }
    if (editor.profile_id === feedContext.current?.id) { feedBlocked.current = true; clearFeed(currentEditorProfile ?? null); }
    setBusy(true);
    try {
      const payload = profilePayload(editor);
      if (editor.profile_id && editor.version) await api.updateProfile(editor.profile_id, { ...payload, version: editor.version });
      else await api.createProfile(payload);
      await Promise.all([refreshMe(), refreshTemplates()]);
      feedBlocked.current = false;
      await refreshFeed(selectedFeedOptions.current.bucket, selectedFeedOptions.current.filters);
      setEditor(null);
      setScreen('feed');
      showToast('Профиль сохранён');
    } catch (reason) { report(reason); feedBlocked.current = false; void refreshMe().then(() => refreshFeed(selectedFeedOptions.current.bucket, selectedFeedOptions.current.filters)).catch(report); }
    finally { setBusy(false); }
  };
  const activateProfile = async (id: string) => {
    const profile = me?.profiles.find(item => item.profile_id === id) ?? null;
    selectedFeedOptions.current.bucket = 'all';
    setBucket('all');
    feedBlocked.current = true;
    clearFeed(profile);
    setMe(current => current ? { ...current, active_profile_id: id, profiles: current.profiles.map(item => ({ ...item, is_active: item.profile_id === id })) } : current);
    setBusy(true);
    try {
      await api.activateProfile(id);
      await Promise.all([refreshMe(), refreshTemplates()]);
      feedBlocked.current = false;
      await refreshFeed(selectedFeedOptions.current.bucket, selectedFeedOptions.current.filters);
      showToast('Активный профиль изменён');
    } catch (reason) { report(reason); feedBlocked.current = false; void refreshMe().then(() => refreshFeed(selectedFeedOptions.current.bucket, selectedFeedOptions.current.filters)).catch(report); }
    finally { setBusy(false); }
  };
  const deleteProfile = async () => {
    if (!editor?.profile_id || !window.confirm('Удалить этот профиль? Сохранённые вакансии останутся.')) return;
    setBusy(true);
    try {
      await api.deleteProfile(editor.profile_id);
      await Promise.all([refreshMe(), refreshTemplates()]);
      await refreshFeed('all');
      setEditor(null);
      showToast('Профиль удалён');
    } catch (reason) { report(reason); }
    finally { setBusy(false); }
  };
  const toggleSaved = async (vacancy: CandidateVacancy, premium = false) => {
    const id = vacancy.vacancy_id ?? vacancy.id;
    if (!id) return;
    setBusy(true);
    try {
      if (vacancy.saved) await api.unsave(id);
      else if (premium && run && vacancy.id) await api.savePremium(run.id, vacancy.id);
      else await api.save(id);
      await Promise.all([refreshSaved(), refreshFeed(bucket)]);
      if (premium && run) {
        const id = run.id;
        const request = ++resultsRequest.current;
        const updated = await api.results(id);
        if (selectedRunId.current === id && resultsRequest.current === request) setResults(updated.items);
      }
      setSelected(current => current && (current.vacancy_id ?? current.id) === id ? { ...current, saved: !current.saved } : current);
      showToast(vacancy.saved ? 'Убрано из сохранённых' : 'Вакансия сохранена');
    } catch (reason) { report(reason); }
    finally { setBusy(false); }
  };
  const startPremium = async () => {
    if (!selectedTemplate) return;
    setBusy(true);
    try {
      const intent = `web-${crypto.randomUUID()}`;
      const started = await api.startRun(selectedTemplate, intent);
      selectedRunId.current = started.id;
      resultsRequest.current += 1;
      setRun(started);
      setRuns(current => [started, ...current.filter(item => item.id !== started.id)]);
      setResults([]);
      showToast('Поиск поставлен в очередь');
    } catch (reason) { report(reason); }
    finally { setBusy(false); }
  };
  const cancelPremium = async () => {
    if (!run) return;
    try {
      const cancelled = await api.cancelRun(run.id);
      if (selectedRunId.current !== cancelled.id) return;
      setRun(cancelled);
      setRuns(current => [cancelled, ...current.filter(item => item.id !== cancelled.id)]);
      showToast('Поиск отменён');
    }
    catch (reason) { report(reason); }
  };
  const loadMore = async () => {
    try {
      if (feedNextCursor) await refreshFeed(bucket, feedFilters, 0, feedNextCursor);
    } catch (reason) { report(reason); }
  };
  const filteredFeed = useMemo(() => {
    const normalized = query.toLocaleLowerCase('ru');
    if (!normalized) return feed;
    return feed.filter(item => `${item.title} ${item.company} ${item.tags.join(' ')}`.toLocaleLowerCase('ru').includes(normalized));
  }, [feed, query]);
  useEffect(() => {
    if (!wideLayout || screen !== 'feed' || !filteredFeed.length) return;
    if (!selected || !filteredFeed.some(item => item.vacancy_id === selected.vacancy_id)) setSelected(filteredFeed[0]);
  }, [wideLayout, screen, filteredFeed, selected]);
  const statusText = run?.status === 'queued' ? 'В очереди' : run?.status === 'running' ? premiumPhases[run.phase ?? ''] ?? 'Идёт поиск' : run?.status === 'completed' ? 'Поиск завершён' : run?.status === 'cancelled' ? 'Поиск отменён' : run?.status === 'completed_with_errors' ? 'Завершён с ошибками' : run?.status === 'failed' ? 'Ошибка поиска' : 'Поиск не запущен';
  const isRunActive = !!run && ['queued', 'running'].includes(run.status);
  const runStatusTone = run?.status === 'completed' ? 'success' : run?.status === 'completed_with_errors' || run?.status === 'failed' ? 'error' : run?.status === 'cancelled' ? 'muted' : 'active';
  const runMetrics = run?.metrics ?? {};
  const runDate = (value?: string) => value && !Number.isNaN(new Date(value).getTime()) ? new Date(value).toLocaleString('ru-RU', { day: '2-digit', month: 'short', hour: '2-digit', minute: '2-digit' }) : 'Время неизвестно';


  if (loading) return <CandidateLoading theme={theme} message="Загружаем вакансии"/>;
  if (!me) return <div className="miniapp ma-live-loading" data-theme={theme}><strong>Не удалось открыть Mini App</strong><p>{error || 'Откройте приложение заново через бот в Telegram.'}</p><button className="ma-primary-button" type="button" onClick={() => window.location.reload()}>Повторить</button></div>;

  return <div className="miniapp"
    onKeyDownCapture={event => { if (event.key === 'Enter' || event.key === ' ' || event.key === 'Escape') event.currentTarget.dataset.keyboardMotion = 'true'; }}
    onPointerDownCapture={event => { delete event.currentTarget.dataset.keyboardMotion; }}
    data-theme={theme} data-onboarding={me.profiles.length === 0 ? 'true' : undefined}><div className="ma-app" inert={!!editor || !!selected && screen !== 'feed'}>
    <aside className={`ma-sidebar ${mobileMenu ? 'ma-sidebar-open' : ''}`} aria-label="Навигация">
      <div className="ma-brand"><OrbitMark size={39}/><div><strong>radar<span className="ma-brand-dot">.</span></strong><small>вакансии для вас</small></div></div>

      <nav className="ma-nav" aria-label="Навигация">{navigation.map(item => <button key={item.id} type="button" className={`ma-nav-item ${screen === item.id ? 'active' : ''}`} aria-current={screen === item.id ? 'page' : undefined} onClick={() => openScreen(item.id)}><Glyph>{item.icon}</Glyph><span>{item.label}</span>{item.id === 'saved' && saved.length > 0 && <em>{saved.length}</em>}</button>)}</nav>
      <div className="ma-sidebar-spacer"/>

      <div className="ma-sidebar-footer"><div className="ma-avatar">{(me.user.first_name || 'U')[0].toUpperCase()}</div><div><strong>{me.user.first_name || 'Пользователь'}</strong><small>Candidate Bot</small></div></div>
    </aside>
    <main className="ma-main"><header className="ma-topbar"><button className="ma-mobile-menu ma-icon-button" type="button" aria-label="Открыть меню" aria-expanded={mobileMenu} onClick={() => setMobileMenu(value => !value)}><Glyph>☰</Glyph></button><div className="ma-breadcrumb"><strong>{navigation.find(item => item.id === screen)?.label}</strong></div><div className="ma-topbar-actions"><button className="ma-theme-button" type="button" aria-label={theme === 'light' ? 'Включить тёмную тему' : 'Включить светлую тему'} onClick={onToggleTheme}><Glyph>{theme === 'light' ? '☾' : '☀'}</Glyph></button>{onLogout && <button className="ma-logout-button" type="button" onClick={onLogout}>Выйти</button>}</div></header>
      <div className="ma-content" key={screen}>{error && <div className="ma-live-error" role="alert"><span>{error}</span><button type="button" aria-label="Закрыть ошибку" onClick={() => setError('')}>×</button></div>}
        {screen === 'feed' && <>
          <div className="ma-section-heading ma-feed-heading"><div><h1>Подходящие вакансии <span className="ma-heading-count" aria-label={feedTotalIsFinal ? `${feedTotal} вакансий` : `Предварительно найдено ${feedTotal}`}>{feedTotalIsFinal ? feedTotal : `${feedTotal}…`}</span></h1></div><button className="ma-text-action" type="button" aria-label="Обновить вакансии" onClick={() => void (feedContext.current && !feedNeedsSync.current ? refreshFeed() : syncFeedProfile()).catch(report)}><Glyph size={16}>↻</Glyph><span>Обновить</span></button></div>
          <section className="ma-active-profile-strip" aria-label="Активный профиль и параметры подбора"><div className="ma-active-profile-copy" key={active?.profile_id}><span className="ma-profile-label">Активный профиль</span><strong>{active?.name ?? 'не выбран'}</strong><span>{active ? `${directionLabel(active.direction_id)} · ${roleLabel(active.role_id)}` : 'Создайте профиль для персональной ленты.'}</span></div><div className="ma-active-profile-filters">{active && <>{(active.preferences.seniority ?? []).map(value => <span key={`grade-${value}`}>{value[0]?.toLocaleUpperCase('ru')}{value.slice(1)}</span>)}{(active.preferences.stacks ?? []).map(value => <span key={`stack-${value}`}>{stackLabel(value)}</span>)}{(active.preferences.formats ?? []).map(value => <span key={`format-${value}`}>{filterOptions.formats.find(option => option.value === value)?.label ?? value}</span>)}{(active.preferences.geography ?? []).map(value => <span key={`region-${value}`}>{filterOptions.geography.find(option => option.value === value)?.label ?? value}</span>)}{(active.preferences.vacancy_languages ?? []).map(value => <span key={`lang-${value}`}>{filterOptions.vacancyLanguages.find(option => option.value === value)?.label ?? value}</span>)}{(active.preferences.required_skills ?? []).map(value => <span key={`required-${value}`}>{value}</span>)}{(active.preferences.excluded_skills ?? []).map(value => <span key={`excluded-${value}`}>Исключаем: {value}</span>)}{!(active.preferences.seniority?.length || active.preferences.stacks?.length || active.preferences.formats?.length || active.preferences.geography?.length || active.preferences.vacancy_languages?.length || active.preferences.required_skills?.length || active.preferences.excluded_skills?.length) && <span>Без ограничений в профиле</span>}</>}</div><button type="button" className="ma-profile-edit-link" onClick={() => openScreen('profiles')}>Настроить профиль</button></section>
          <div className="ma-feed-layout"><section className="ma-feed-listing" aria-label="Подходящие вакансии">
          <div className="ma-feed-controls"><div className="ma-feed-toolbar"><div className="ma-filters" role="tablist" aria-label="Период вакансий" onKeyDown={event => {
            const tabs = Array.from(event.currentTarget.querySelectorAll<HTMLButtonElement>('[role=tab]'));
            const index = tabs.indexOf(event.target as HTMLButtonElement);
            const target = event.key === 'Home' ? 0 : event.key === 'End' ? tabs.length - 1 :
              event.key === 'ArrowRight' ? (index + 1) % tabs.length :
              event.key === 'ArrowLeft' ? (index + tabs.length - 1) % tabs.length : -1;
            if (target >= 0) { event.preventDefault(); tabs[target]?.focus(); }
          }}>{([['all', 'Все'], ['new', 'Новые · 24 ч'], ['older', 'Ранее'], ['undated', 'Без даты']] as const).map(([id, label]) => <button key={id} role="tab" aria-selected={bucket === id} tabIndex={bucket === id ? 0 : -1} type="button" className={bucket === id ? 'selected' : ''} onClick={() => chooseBucket(id)}>{label}</button>)}</div><label className="ma-search-box"><Glyph size={16}>⌕</Glyph><input aria-label="Поиск по текущей выдаче" placeholder="Поиск в выдаче" value={query} onChange={event => setQuery(event.target.value)}/></label><button type="button" className="ma-feed-filter-button" aria-expanded={filtersOpen} aria-haspopup={compactFilters ? 'dialog' : undefined} aria-controls={filtersOpen ? 'ma-feed-filter-panel' : undefined} onClick={() => { setDraftFilters(feedFilters); setFiltersOpen(value => !value); }}>Фильтры {Object.values(feedFilters).flat().length > 0 && `· ${Object.values(feedFilters).flat().length}`}</button></div>
          <MotionPresence>{filtersOpen && <><button className="ma-filter-scrim" type="button" tabIndex={-1} aria-hidden="true" aria-label="Закрыть фильтры" onClick={() => setFiltersOpen(false)}/><section ref={filtersRef} id="ma-feed-filter-panel" tabIndex={-1} className="ma-feed-filter-panel" role={compactFilters ? 'dialog' : 'region'} aria-modal={compactFilters ? true : undefined} aria-label="Фильтры выдачи"><div className="ma-filter-sheet-heading"><strong>Фильтры ленты</strong><button className="ma-icon-button" type="button" aria-label="Закрыть фильтры" data-initial-focus onClick={closeFilters}><Glyph>×</Glyph></button></div><div className="ma-feed-filter-fields">{([['formats', 'Формат работы'], ['geography', 'Регион'], ['vacancyLanguages', 'Язык вакансии']] as const).map(([key, label]) => <MultiSelect key={key} label={label} options={filterOptions[key]} selected={draftFilters[key]} onChange={values => setDraftFilters(current => ({ ...current, [key]: values }))} open={openFeedMulti === key} onToggle={() => setOpenFeedMulti(current => current === key ? null : key)}/>)}</div><div className="ma-feed-filter-actions"><button type="button" onClick={() => setDraftFilters({ formats: [], geography: [], vacancyLanguages: [] })}>Сбросить</button><button type="button" className="ma-primary-button" onClick={() => { selectedFeedOptions.current.filters = draftFilters; setFeedFilters(draftFilters); if (feedNeedsSync.current) { setFiltersOpen(false); setOpenFeedMulti(null); return; } setFeed([]); setFeedTotal(0); setSelected(null); setFeedState('updating'); setFiltersOpen(false); setOpenFeedMulti(null); void refreshFeed(bucket, draftFilters).catch(report); }}>Показать вакансии</button></div><p>Действуют только в ленте. Профиль и уведомления не меняются.</p></section></>}</MotionPresence></div>
          {bucket === 'older' && <div className="ma-live-period"><label htmlFor="ma-older-days">Показать за последние</label><select id="ma-older-days" value={olderDays} onChange={event => void updateOlderDays(Number(event.target.value))}>{[3, 7, 14, 30, olderDays].filter((days, index, all) => days <= maxOlderDays && all.indexOf(days) === index).sort((a, b) => a - b).map(days => <option key={days} value={days}>{days} дней</option>)}</select></div>}
          {filteredFeed.length > 0 && <div className="ma-vacancy-grid" role="list">{filteredFeed.map((item, index) => <div role="listitem" key={item.vacancy_id} onKeyDown={event => { if (event.key !== 'ArrowDown' && event.key !== 'ArrowUp') return; event.preventDefault(); const next = filteredFeed[index + (event.key === 'ArrowDown' ? 1 : -1)]; if (next) { setSelected(next); document.getElementById(`vacancy-${next.vacancy_id}`)?.querySelector<HTMLButtonElement>('button.ma-vacancy-title')?.focus(); } }}><VacancyCard selected={selected?.vacancy_id === item.vacancy_id} busy={busy} onSelect={setSelected} onSave={toggleSaved} item={item} id={`vacancy-${item.vacancy_id}`}/></div>)}</div>}
          {feedState === 'updating' && active ? <div className={`ma-feed-updating ${feed.length ? 'is-partial' : ''}`} role={feed.length ? 'note' : 'status'} aria-live="polite"> {feed.length ? 'Показываем подтверждённые совпадения, подбор ещё обновляется.' : `Обновляем подбор для профиля «${active.name}».`}{feedProgress.total > 0 && ` Обработано ${feedProgress.processed} из ${feedProgress.total}.`}</div> : null}
          {feedState === 'ready' && !filteredFeed.length ? <div className="ma-empty"><span><Glyph size={26}>⌕</Glyph></span><h3>Пока нет вакансий по этим условиям</h3><p>{active ? 'Попробуйте другой период или измените фильтры.' : me.profiles.length ? 'Выбери активный профиль.' : 'Сначала создай активный профиль.'}</p><button type="button" onClick={() => openScreen('profiles')}>Мои профили →</button></div> : null}
          {feedState === 'ready' && feedNextCursor && <button className="ma-live-more" type="button" onClick={() => void loadMore()}>Показать ещё</button>}

          </section><aside ref={detailsRef} tabIndex={selected && !wideLayout ? -1 : undefined} aria-hidden={!wideLayout && !selected || undefined} className={`ma-details-panel ${selected ? 'is-open' : ''}`} role={wideLayout ? 'region' : 'dialog'} aria-modal={wideLayout ? undefined : selected ? 'true' : undefined} aria-label="Подробности вакансии">
            <MotionPresence retain={!wideLayout && feed.length > 0}>{selected && <div className="ma-details-surface"><header className="ma-details-header"><button className="ma-details-back" type="button" data-initial-focus onClick={() => setSelected(null)}><Glyph size={17}>←</Glyph><span>{wideLayout ? 'Снять выбор' : 'К списку'}</span></button></header>
              <div className="ma-details-scroll" tabIndex={0} role="region" aria-label="Текст вакансии" key={selected.vacancy_id}>
                <VacancyDescription item={selected} sourceText={sourceText} sourceLoading={sourceLoading}/>
              </div><footer className="ma-details-actions"><button className={`ma-secondary-button ${selected.saved ? 'is-saved' : ''}`} type="button" disabled={busy} onClick={() => void toggleSaved(selected, !!selected.id)}><SaveStar/>{selected.saved ? 'Сохранено' : 'Сохранить'}</button>{selected.post_link?.startsWith('https://') && <a className="ma-primary-button" href={selected.post_link} target="_blank" rel="noreferrer">Открыть источник</a>}</footer></div>}</MotionPresence>{!selected && wideLayout && <div className="ma-details-empty"><span>Выберите вакансию в списке</span></div>}
          </aside></div>
        </>}
        {screen === 'saved' && <><section className="ma-page-heading"><div><h1>Сохранённые <span className="ma-heading-count">{saved.length}</span></h1></div></section>{saved.length ? <div className="ma-vacancy-grid">{saved.map(item => <VacancyCard selected={selected?.vacancy_id === item.vacancy_id} busy={busy} onSelect={setSelected} onSave={toggleSaved} key={item.vacancy_id} item={item}/>)}</div> : <div className="ma-empty"><h3>Нет сохранённых вакансий</h3><p>Нажмите на звезду рядом с вакансией, чтобы сохранить её.</p><button type="button" onClick={() => openScreen('feed')}>Смотреть вакансии →</button></div>}</>}
        {screen === 'profiles' && <><section className="ma-page-heading"><div><h1>Мои профили</h1><p>Для ленты и уведомлений активным может быть только один профиль.</p></div><button className="ma-primary-button" type="button" onClick={() => setEditor(initialEditor())}><Glyph size={19}>＋</Glyph> Новый профиль</button></section><div className="ma-profile-list">{me.profiles.map(profile => <article className={`ma-profile-card ${profile.is_active ? 'is-active' : ''}`} key={profile.profile_id}><div className="ma-profile-leading"><div><div className="ma-profile-title-row"><h2>{profile.name}</h2>{profile.is_active && <span className="ma-active-badge">Активный</span>}</div><p>{directionLabel(profile.direction_id)} · {roleLabel(profile.role_id)}</p></div></div><div className="ma-profile-chips"><span>{profile.preferences.seniority?.length ? profile.preferences.seniority.map(grade => grade[0].toUpperCase() + grade.slice(1)).join(', ') : 'Любой грейд'}</span>{(profile.preferences.stacks ?? []).length > 0 && <span>{profile.preferences.stacks?.map(stackLabel).join(', ')}</span>}{(profile.preferences.required_skills ?? []).slice(0, 3).map(skill => <span key={skill}>{skill}</span>)}<span>{deliveryLabels[profile.preferences.delivery_mode ?? 'immediate']}</span></div><div className="ma-profile-actions"><button type="button" className="ma-profile-edit" onClick={() => setEditor(editorFrom(profile))}><Glyph size={16}>✎</Glyph> Изменить</button>{!profile.is_active && <button type="button" className="ma-profile-activate" disabled={busy} onClick={() => void activateProfile(profile.profile_id)}>Сделать активным →</button>}</div></article>)}</div>{me.profiles.length === 0 && <div className="ma-empty"><span><Glyph size={27}>♙</Glyph></span><h3>Создай первый профиль</h3><p>Выбери направление, роль и навыки, чтобы получить личную ленту.</p><button type="button" onClick={() => setEditor(initialEditor())}>Создать профиль →</button></div>}</>}
        {screen === 'premium' && <>
          <section className="ma-page-heading ma-premium-heading">
            <div><h1>Premium поиск</h1><p>Поиск по истории каналов Telegram.</p></div>

          </section>
          <div className="ma-premium-workspace">
            <div className="ma-premium-main">
              <section className="ma-premium-card">
                <div className="ma-premium-card-heading"><div><h2>Настройки поиска</h2></div></div>
                <div className="ma-premium-fields">
                  <div><label id="ma-premium-profile-label">Активный профиль</label><button type="button" className="ma-input-button" aria-labelledby="ma-premium-profile-label ma-premium-profile-name" onClick={() => openScreen('profiles')}><span className="ma-input-profile"><Glyph size={17}>♙</Glyph><span id="ma-premium-profile-name">{active?.name ?? 'Выберите профиль'}</span></span><Glyph size={17}>›</Glyph></button></div>
                  <div><label htmlFor="ma-live-template">Шаблон запроса</label><select id="ma-live-template" value={selectedTemplate} onChange={event => setSelectedTemplate(event.target.value)} disabled={!templates.length}>{templates.length ? templates.map(item => <option key={item.id} value={item.id}>{item.label}</option>) : <option value="">Нет шаблонов</option>}</select></div>
                </div>
                <div className="ma-query-preview"><span>Запрос</span><strong>{templates.find(item => item.id === selectedTemplate)?.query ?? (active ? 'Нет доступных шаблонов' : 'Выберите активный профиль')}</strong></div>
                <div className="ma-premium-action-row"><button className="ma-primary-button" type="button" disabled={!active || !me.premium_enabled || !selectedTemplate || busy || hasActiveRun} onClick={() => void startPremium()}><Glyph>✦</Glyph> Запустить поиск</button><span>{!me.premium_enabled ? 'Premium поиск сейчас недоступен.' : hasActiveRun ? 'Дождитесь окончания текущего поиска.' : 'Поиск использует настройки профиля на момент запуска.'}</span></div>
              </section>

              {run ? <section className="ma-search-progress-card" aria-labelledby="ma-run-title">
                <div className="ma-run-header"><div><h2 id="ma-run-title">{run.query || 'Поиск вакансий'}</h2><p>Запущен {runDate(run.created_at)}</p></div><div className="ma-run-header-actions"><span className={`ma-run-status is-${runStatusTone}`}><i/><span className="ma-run-phase" role="status">{statusText}</span></span><button className="ma-text-action" type="button" aria-label="Обновить статус" onClick={() => void refreshRun(run.id).catch(report)}><Glyph size={17}>↻</Glyph></button></div></div>
                <div className="ma-run-timeline" aria-label="Этапы поиска">
                  {[['Запрос принят', 0], ['Поиск в Telegram', 1], ['Анализ вакансий', 2], ['Готово', 3]].map(([label, index]) => {
                    const step = Number(index);
                    const phase = run.phase ?? '';
                    const currentStep = !isRunActive ? 3 : run.status === 'queued' ? 0 : phase === 'analyzing' || phase === 'llm_retry' ? 2 : phase === 'quota_check' ? 0 : 1;
                    const stepState = step < currentStep || !isRunActive && run.status === 'completed' ? 'done' : step === currentStep && isRunActive ? 'current' : !isRunActive && run.status !== 'completed' && step === 3 ? 'stopped' : '';
                    return <div className={`ma-run-step ${stepState}`} key={label}><span>{stepState === 'done' ? '✓' : step + 1}</span><b>{label}</b></div>;
                  })}
                </div>
                {isRunActive && <div className="ma-run-live-note">Обновляется каждые 5 секунд <button type="button" onClick={() => void cancelPremium()}>Отменить</button></div>}
                {run.error_reason && <div className="ma-run-error" role="alert"><Glyph size={18}>ⓘ</Glyph><div><strong>{run.status === 'completed_with_errors' ? 'Поиск завершён не полностью' : 'Не удалось выполнить поиск'}</strong><p>{premiumReasons[run.error_reason] ?? premiumReasons.premium_search_failed}</p></div></div>}
                <div className="ma-run-metrics" aria-label="Статистика запуска">
                  {[["Просмотрено", runMetrics.scanned ?? 0], ["Найдено", runMetrics.found ?? 0], ["В анализе", runMetrics.pending ?? 0], ["Подтверждено", run.confirmed_count], ["Отклонено", runMetrics.rejected ?? 0], ["Ошибки", runMetrics.errors ?? 0]].map(([label, value]) => <div className="ma-run-metric" key={String(label)}><span>{label}</span><strong>{Number(value).toLocaleString('ru-RU')}</strong></div>)}
                </div>
                {run.source_states && Object.keys(run.source_states).length > 0 && <div className="ma-source-status"><span>Источники</span>{Object.entries(run.source_states).map(([source, state]) => <div key={source}><i className={state.status === 'completed' ? 'is-ok' : state.status === 'failed' ? 'is-error' : ''}/><strong>{source === 'premium' ? 'Telegram Premium' : source}</strong><small>{state.reason ? premiumReasons[state.reason] ?? state.reason : state.status === 'completed' ? 'Завершён' : state.status === 'failed' ? 'Ошибка' : state.status === 'running' ? 'В работе' : state.status === 'queued' ? 'В очереди' : state.status === 'unavailable' ? 'Недоступен' : state.status}</small></div>)}</div>}
              </section> : <section className="ma-run-empty"><div><strong>Запусков пока нет</strong></div></section>}

              {run && <section className="ma-run-history" aria-labelledby="ma-history-title"><div className="ma-run-history-heading"><div><h2 id="ma-history-title">Последние запуски</h2></div><button className="ma-text-action" type="button" onClick={() => void refreshRuns().catch(report)}><Glyph size={16}>↻</Glyph><span>Обновить</span></button></div>
                {runs.length ? <div className="ma-run-history-list">{runs.map(item => <button className={`ma-history-item ${item.id === run.id ? 'is-selected' : ''}`} type="button" key={item.id} aria-current={item.id === run.id ? 'true' : undefined} onClick={() => { if (selectedRunId.current === item.id) return; selectedRunId.current = item.id; resultsRequest.current += 1; setResults([]); setRun(item); }}><span className={`ma-history-dot is-${item.status === 'completed' ? 'success' : item.status === 'failed' || item.status === 'completed_with_errors' ? 'error' : ['queued', 'running'].includes(item.status) ? 'active' : 'muted'}`}/><span className="ma-history-copy"><strong>{item.query || 'Поиск вакансий'}</strong><small>{runDate(item.created_at)} · {item.confirmed_count} подтверждено</small></span><span className="ma-history-label">{item.status === 'completed' ? 'Готово' : item.status === 'completed_with_errors' ? 'С ошибками' : item.status === 'failed' ? 'Ошибка' : item.status === 'cancelled' ? 'Отменён' : item.status === 'queued' ? 'В очереди' : item.status === 'running' ? 'В работе' : item.status}</span><Glyph size={16}>›</Glyph></button>)}</div> : <p className="ma-history-empty">История появится после первого запуска.</p>}
              </section>}

              {run && <section className="ma-premium-results-section"><div className="ma-section-heading ma-premium-results-heading"><div><h2>Подтверждённые вакансии <span className="ma-heading-count">{results.length}</span></h2></div></div>{results.length > 0 ? <div className="ma-vacancy-grid ma-premium-results">{results.map(item => <VacancyCard selected={selected?.vacancy_id === item.vacancy_id} busy={busy} onSelect={setSelected} onSave={toggleSaved} key={item.id} item={item} premium/>)}</div> : <div className="ma-results-empty">{isRunActive ? 'Подтверждённые совпадения появятся здесь по мере обработки.' : 'В этом запуске нет подтверждённых вакансий.'}</div>}</section>}
            </div>
            <aside className="ma-premium-aside"><div className="ma-how-card"><h3>Ограничения поиска</h3><div className="ma-how-step"><b>7</b><p>дней истории Telegram</p></div><div className="ma-how-step"><b>50</b><p>вакансий максимум</p></div></div></aside>
          </div>
        </>}
      </div>
    </main>
    <nav className="ma-mobile-nav" aria-label="Основные разделы">{navigation.map(item => <button key={item.id} type="button" className={screen === item.id ? 'active' : ''} aria-current={screen === item.id ? 'page' : undefined} onClick={() => openScreen(item.id)}><Glyph size={20}>{item.icon}</Glyph><span>{item.id === 'feed' ? 'Лента' : item.id === 'saved' ? 'Сохранено' : item.id === 'profiles' ? 'Профили' : 'Premium'}</span></button>)}</nav>
  </div>
    <MotionPresence>{editor && <div className="ma-overlay" role="presentation" onMouseDown={event => { if (event.target === event.currentTarget && me.profiles.length > 0) setEditor(null); }}><section className="ma-dialog ma-profile-dialog" ref={editorRef} tabIndex={-1} role="dialog" aria-modal="true" aria-labelledby="ma-editor-title"><div className="ma-dialog-head"><div><h2 id="ma-editor-title" tabIndex={-1} data-initial-focus>{me.profiles.length === 0 ? 'Что вам подходит?' : editor.profile_id ? 'Изменить профиль' : 'Новый профиль'}</h2><p>Укажите роль, навыки и частоту уведомлений.</p></div>{me.profiles.length > 0 && <button type="button" className="ma-icon-button" aria-label="Закрыть" onClick={() => setEditor(null)}>×</button>}</div><div className="ma-dialog-body"><div className="ma-form-grid"><label className="ma-field ma-field-full">Название профиля<input value={editor.name} onChange={event => setEditor({ ...editor, name: event.target.value })} placeholder="Например, Go Backend" maxLength={80}/></label><label className="ma-field">Направление<select value={editor.direction_id} onChange={event => { setEditor({ ...editor, direction_id: event.target.value, role_id: '', stacks: [] }); setOpenMulti(null); }}>{editorDirections.map(direction => <option key={direction.id} value={direction.id}>{direction.label}</option>)}</select></label><label className="ma-field">{editor.direction_id === 'development' ? 'Вид разработки' : 'Роль'}<select value={editor.role_id} onChange={event => { setEditor({ ...editor, role_id: event.target.value, stacks: [] }); setOpenMulti(null); }}><option value="">Выберите роль</option>{editorDirections.find(direction => direction.id === editor.direction_id)?.roles.map(role => <option key={role.id} value={role.id}>{role.label}</option>)}</select></label>{editor.role_id && <MultiSelect label={editor.direction_id === 'development' ? 'Язык разработки' : 'Стек'} options={stackOptions} selected={editor.stacks} onChange={stacks => setEditor({ ...editor, stacks })} open={openMulti === 'stacks'} onToggle={() => setOpenMulti(current => current === 'stacks' ? null : 'stacks')}/>}<MultiSelect label="Грейды" options={grades.map(grade => ({ value: grade.toLowerCase(), label: grade }))} selected={editor.grades} onChange={selectedGrades => setEditor({ ...editor, grades: selectedGrades })} open={openMulti === 'grades'} onToggle={() => setOpenMulti(current => current === 'grades' ? null : 'grades')}/><MultiSelect label="Формат работы" options={filterOptions.formats} selected={editor.formats} onChange={values => setEditor({ ...editor, formats: values })} open={openMulti === 'formats'} onToggle={() => setOpenMulti(current => current === 'formats' ? null : 'formats')}/><MultiSelect label="Регион" options={filterOptions.geography} selected={editor.geography} onChange={values => setEditor({ ...editor, geography: values })} open={openMulti === 'geography'} onToggle={() => setOpenMulti(current => current === 'geography' ? null : 'geography')}/><MultiSelect label="Язык вакансии" options={filterOptions.vacancyLanguages} selected={editor.vacancyLanguages} onChange={values => setEditor({ ...editor, vacancyLanguages: values })} open={openMulti === 'vacancyLanguages'} onToggle={() => setOpenMulti(current => current === 'vacancyLanguages' ? null : 'vacancyLanguages')}/><label className="ma-field">Уведомления<select value={editor.delivery} onChange={event => setEditor({ ...editor, delivery: event.target.value as Editor['delivery'] })}><option value="immediate">Сразу</option><option value="hourly">Раз в час</option><option value="manual">Только вручную</option></select></label><label className="ma-field ma-field-full">Ключевые навыки <small>через запятую · достаточно одного совпадения</small><input value={editor.skills} onChange={event => setEditor({ ...editor, skills: event.target.value })} placeholder={skillExamples[editor.role_id] ?? "Go, PostgreSQL, Kafka"}/></label><label className="ma-field ma-field-full">Слова-исключения <small>через запятую</small><input value={editor.excluded} onChange={event => setEditor({ ...editor, excluded: event.target.value })} placeholder="стажировка, офис"/></label></div></div><div className="ma-dialog-footer">{editor.profile_id && <button className="ma-delete-button" type="button" onClick={() => void deleteProfile()}>Удалить</button>}{me.profiles.length > 0 && <button className="ma-secondary-button" type="button" onClick={() => setEditor(null)}>Отмена</button>}<button className="ma-primary-button" type="button" disabled={busy} onClick={() => void saveProfile()}>{me.profiles.length === 0 ? 'Открыть вакансии →' : 'Сохранить профиль →'}</button></div></section></div>}</MotionPresence>
    <MotionPresence>{selected && screen !== 'feed' && <div className="ma-overlay" role="presentation" onMouseDown={event => { if (event.target === event.currentTarget) setSelected(null); }}><section className="ma-dialog ma-detail-dialog" ref={vacancyDialogRef} tabIndex={-1} role="dialog" aria-modal="true" aria-labelledby="ma-detail-title"><div className="ma-dialog-head ma-detail-dialog-close"><button type="button" className="ma-icon-button" aria-label="Закрыть" data-initial-focus onClick={closeDetails}>×</button></div><div className="ma-dialog-body ma-details-scroll" tabIndex={0} role="region" aria-label="Текст вакансии"><VacancyDescription item={selected} sourceText={sourceText} sourceLoading={sourceLoading} titleId="ma-detail-title"/></div><div className="ma-dialog-footer"><button className="ma-secondary-button" type="button" onClick={() => void toggleSaved(selected, !!selected.id)}>{selected.saved ? 'Сохранено' : 'Сохранить'}</button>{selected.post_link.startsWith('https://') && <a className="ma-primary-button" href={selected.post_link} target="_blank" rel="noreferrer">Открыть источник</a>}</div></section></div>}</MotionPresence>
    <MotionPresence>{toast && <div className="ma-toast" role="status">✓ {toast}</div>}</MotionPresence>
  </div>;
}
