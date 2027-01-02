import { cn } from "@/lib/utils";

interface JuabLogoProps {
  markOnly?: boolean;
  size?: number;
  className?: string;
}

/**
 * Original Get JUAB brand mark: rounded emerald beacon tile with a custom
 * geometric "J" trajectory arc, upward verified-check vertex, and signal node.
 */
export function JuabLogo({ markOnly = false, size = 30, className }: JuabLogoProps) {
  return (
    <span className={cn("inline-flex items-center gap-2.5 select-none", className)}>
      <svg
        width={size}
        height={size}
        viewBox="0 0 32 32"
        fill="none"
        xmlns="http://www.w3.org/2000/svg"
        aria-hidden="true"
        className="shrink-0"
      >
        <defs>
          <linearGradient id="juab-tile" x1="2" y1="2" x2="30" y2="30" gradientUnits="userSpaceOnUse">
            <stop offset="0%" stopColor="#10b981" />
            <stop offset="100%" stopColor="#047857" />
          </linearGradient>
        </defs>
        <rect x="1.5" y="1.5" width="29" height="29" rx="8.5" fill="url(#juab-tile)" />
        {/* Original "J" forward trajectory arc */}
        <path
          d="M19.5 8.5V18.2C19.5 21.7 16.9 24.2 13.4 24.2C11.2 24.2 9.4 23.2 8.4 21.5"
          stroke="#FFFFFF"
          strokeWidth="2.8"
          strokeLinecap="round"
        />
        {/* Upward verified-signal chevron wing */}
        <path
          d="M12.2 15.6L15.1 18.2L23.2 10.6"
          stroke="#D1FAE5"
          strokeWidth="2.3"
          strokeLinecap="round"
          strokeLinejoin="round"
        />
        {/* Single beacon node */}
        <circle cx="10.2" cy="9.8" r="2" fill="#ECFDF5" />
      </svg>
      {!markOnly && (
        <span className="text-[17px] font-semibold tracking-tight text-foreground">
          Get <span className="text-accent">JUAB</span>
        </span>
      )}
    </span>
  );
}
