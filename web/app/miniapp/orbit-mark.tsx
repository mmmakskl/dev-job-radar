export default function OrbitMark({ size = 42, animated = false }: { size?: number; animated?: boolean }) {
  return <svg className={`ma-orbit-mark ${animated ? 'is-animated' : ''}`} width={size} height={size} viewBox="0 0 100 100" fill="none" aria-hidden="true">
    <circle cx="50" cy="50" r="34" stroke="currentColor" strokeWidth="5"/>
    <path d="M50 16a34 34 0 0 1 31 20M50 50l21-20" stroke="currentColor" strokeWidth="5" strokeLinecap="round"/>
    <circle cx="50" cy="50" r="6" fill="currentColor"/>
  </svg>;
}
