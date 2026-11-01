import type { ReactNode } from 'react';

/* The one header every workspace page uses: a small label, the title, one line of description
   and the page's actions on the right. Styles: styles/page-kit.css. */
export default function PageHeader({
  eyebrow,
  title,
  description,
  actions,
  className = '',
}: {
  eyebrow?: ReactNode;
  title: ReactNode;
  description?: ReactNode;
  actions?: ReactNode;
  className?: string;
}) {
  return (
    <header className={`cg-page-header ${className}`.trim()}>
      <div className="cg-page-header-text">
        {eyebrow && <span className="sc-eyebrow cg-page-eyebrow">{eyebrow}</span>}
        <h1 className="cg-page-title">{title}</h1>
        {description && <p className="cg-page-desc">{description}</p>}
      </div>
      {actions && <div className="cg-page-actions">{actions}</div>}
    </header>
  );
}
