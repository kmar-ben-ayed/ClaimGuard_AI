import { useId } from 'react';
import '../styles/brand-logo.css';

/* The ClaimGuard lockup: a shield-and-check mark on a navy tile and a two-tone wordmark.
   Shared by the landing page and the sign-in page so the brand looks the same everywhere.
   `onDark` keeps "Claim" white on dark surfaces (the sign-in brand panel) in either theme;
   `showName={false}` draws the mark alone (the workspace sidebar). */
export default function BrandLogo({ size = 36, onDark = false, showName = true }: { size?: number; onDark?: boolean; showName?: boolean }) {
  const gradientId = `cg-brand-shield-${useId().replace(/:/g, '')}`;
  return (
    <span className={`cg-brand${onDark ? ' is-on-dark' : ''}`} style={{ ['--cg-brand-size' as string]: `${size}px` }}>
      <span className="cg-brand-mark" aria-hidden="true">
        <svg width={size * 0.61} height={size * 0.61} viewBox="0 0 24 24" fill="none">
          <defs>
            <linearGradient id={gradientId} x1="4" y1="2" x2="20" y2="22" gradientUnits="userSpaceOnUse">
              <stop offset="0" stopColor="#00f2fe" />
              <stop offset="1" stopColor="#4facfe" />
            </linearGradient>
          </defs>
          <path
            d="M12 2.5l7.5 2.8v6.1c0 4.6-3.1 8.4-7.5 9.6-4.4-1.2-7.5-5-7.5-9.6V5.3L12 2.5z"
            fill={`url(#${gradientId})`}
            fillOpacity="0.16"
            stroke={`url(#${gradientId})`}
            strokeWidth="1.8"
            strokeLinejoin="round"
          />
          <path
            className="cg-brand-check"
            pathLength={1}
            d="M8.4 12.1l2.5 2.5 4.8-5"
            stroke="#ffffff"
            strokeWidth="2"
            strokeLinecap="round"
            strokeLinejoin="round"
          />
        </svg>
      </span>
      {showName && (
        <span className="cg-brand-name">
          Claim<span className="cg-brand-accent">Guard</span>
        </span>
      )}
    </span>
  );
}
