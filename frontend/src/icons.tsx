import type { ReactNode } from "react";

interface IconProps {
  className?: string;
}

function Svg({ className, children }: IconProps & { children: ReactNode }) {
  return (
    <svg
      viewBox="0 0 16 16"
      width="14"
      height="14"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.8"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      className={className}
    >
      {children}
    </svg>
  );
}

export const AppIcon = () => <img src="/icon.svg" alt="" width="22" height="22" />;

// A dashed ring reads as "belongs to no person".
export const LooseIcon = ({ className }: IconProps) => (
  <Svg className={className}>
    <circle cx="8" cy="8" r="5.5" strokeDasharray="2.6 2.4" />
  </Svg>
);

export const HiddenIcon = ({ className }: IconProps) => (
  <Svg className={className}>
    <path d="M1.5 8s2.3-4.5 6.5-4.5S14.5 8 14.5 8s-2.3 4.5-6.5 4.5S1.5 8 1.5 8Z" />
    <path d="M2.5 13.5l11-11" />
  </Svg>
);

export const WarnIcon = ({ className }: IconProps) => (
  <Svg className={className}>
    <path d="M8 2 14.5 13.5h-13Z" />
    <path d="M8 6.5v3.2M8 11.6v.1" />
  </Svg>
);

export const CloseToOtherIcon = ({ className }: IconProps) => (
  <Svg className={className}>
    <circle cx="6" cy="5.5" r="2.5" />
    <path d="M1.8 13.5c0-2.6 1.9-4 4.2-4s4.2 1.4 4.2 4" />
    <path d="M10.2 3.2a2.5 2.5 0 0 1 0 4.6M11.8 9.8c1.5.6 2.4 1.9 2.4 3.7" />
  </Svg>
);

export const CheckIcon = ({ className }: IconProps) => (
  <Svg className={className}>
    <path d="M3 8.5l3.2 3.2L13 4.8" />
  </Svg>
);

export const DismissIcon = ({ className }: IconProps) => (
  <Svg className={className}>
    <path d="M4 4l8 8M12 4l-8 8" />
  </Svg>
);

export const ChevronIcon = ({ className }: IconProps) => (
  <Svg className={className}>
    <path d="M4 6l4 4 4-4" />
  </Svg>
);

export const RefreshIcon = ({ className }: IconProps) => (
  <Svg className={className}>
    <path d="M13.5 8a5.5 5.5 0 1 1-1.6-3.9" />
    <path d="M13.5 2v3h-3" />
  </Svg>
);

export const ChevronLeftIcon = ({ className }: IconProps) => (
  <Svg className={className}>
    <path d="M10 3L5 8l5 5" />
  </Svg>
);

export const ChevronRightIcon = ({ className }: IconProps) => (
  <Svg className={className}>
    <path d="M6 3l5 5-5 5" />
  </Svg>
);

export const PanelIcon = ({ className }: IconProps) => (
  <Svg className={className}>
    <rect x="2" y="3" width="12" height="10" rx="1.5" />
    <path d="M10 3v10" />
  </Svg>
);

// A ring with a gap. Turning it makes the busy spinner, and the same ring at rest is the reduced-motion icon.
export const SpinnerIcon = ({ className }: IconProps) => (
  <Svg className={className}>
    <path d="M8 1.8a6.2 6.2 0 1 0 6.2 6.2" />
  </Svg>
);

export const HourglassIcon = ({ className }: IconProps) => (
  <Svg className={className}>
    <path d="M4 2h8M4 14h8M5 2c0 3 3 4 3 6s-3 3-3 6M11 2c0 3-3 4-3 6s3 3 3 6" />
  </Svg>
);
