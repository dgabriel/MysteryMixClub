import { Button } from "../Button";
import { MODAL_PANEL, MODAL_SCRIM } from "../modalSurface";

/** The reassurance interstitial before Apple's own sign-in window. A modal:
 *  the shared white panel with a dark border (ADR 0038), so its copy is `ink`.
 *  "continue" must call straight into Apple's authorize, since mobile Safari
 *  only opens the sign-in window from a fresh user gesture. */
export function AppleMusicSignInModal({
  onContinue,
  onCancel,
}: {
  onContinue: () => void;
  onCancel: () => void;
}) {
  return (
    <div className={MODAL_SCRIM}>
      <div className={`w-full max-w-sm px-6 py-5 ${MODAL_PANEL}`}>
        <p className="text-sm leading-[1.72] text-ink">
          opens apple&apos;s own sign-in. we never see or store your apple id password.
        </p>
        <p className="mt-3 text-sm leading-[1.72] text-ink">
          before you sign in, check that the page&apos;s address reads apple.com.
        </p>
        <div className="mt-6 flex gap-4">
          <Button onPaper type="button" onClick={onContinue}>
            continue to apple music
          </Button>
          <Button onPaper type="button" variant="ghost" onClick={onCancel}>
            cancel
          </Button>
        </div>
      </div>
    </div>
  );
}
