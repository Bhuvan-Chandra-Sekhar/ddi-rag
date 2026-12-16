import { useRef, useState } from 'react';
import CheckingField from '../components/CheckingField.jsx';
import TagInput from '../components/TagInput.jsx';
import InlineAlert from '../components/InlineAlert.jsx';
import { MAX_MEDS_TOTAL } from '../meta.js';

// Ported from renderChecker(). `draft` is lifted to App (like the
// original's module-level _draft) since Results' "check another"/"start
// over" actions need to mutate the same state this screen reads.
export default function Checker({ draft, setDraft, onSubmit }) {
  const [error, setError] = useState('');
  const checkingRef = useRef(null);
  const currentRef = useRef(null);
  const allergyRef = useRef(null);

  const totalMedsCanAdd = () => (draft.checking ? 1 : 0) + draft.current.length < MAX_MEDS_TOTAL;

  const handleSubmit = (e) => {
    e.preventDefault();
    // Commit any text still sitting in an input the user didn't press
    // Enter/Add on — same intent as the original's leftover-DOM-value read.
    const nextDraft = {
      ...draft,
      checking: checkingRef.current?.flush() ?? draft.checking,
      current: currentRef.current?.flush() ?? draft.current,
      allergies: allergyRef.current?.flush() ?? draft.allergies,
    };
    setDraft(nextDraft);

    // Text typed into a list field but refused at the limit must not be
    // silently dropped while the check proceeds without it.
    if (currentRef.current?.lastCommitRefused() || allergyRef.current?.lastCommitRefused()) {
      setError('One of your entries was not added because the list is full. Remove an item or clear the field to continue.');
      return;
    }

    if ((nextDraft.checking ? 1 : 0) + nextDraft.current.length > MAX_MEDS_TOTAL) {
      setError(`Check up to ${MAX_MEDS_TOTAL} medications at a time. Remove one to continue.`);
      return;
    }
    if (!nextDraft.checking && !nextDraft.current.length) {
      setError('Add at least one drug to check.');
      return;
    }
    setError('');
    onSubmit();
  };

  return (
    <main className="flex-1 w-full max-w-3xl mx-auto px-6 py-16 sm:py-24">
      <div className="reveal">
        <p className="label-tag mb-4" style={{ color: 'var(--accent)' }}>Quick check · no account needed</p>
        <h1 className="font-display text-heading-sm mb-4" style={{ color: 'var(--ink)' }}>What are you checking?</h1>
        <p className="text-prose mb-10" style={{ color: 'var(--ink-soft)', maxWidth: '34rem' }}>
          Tell us the drug or prescription you want checked, and what else you're already
          taking. This guest check is not saved to an account or sent to a care team.
        </p>
        <p className="text-[13px] leading-relaxed -mt-6 mb-10" style={{ color: 'var(--ink-soft)', maxWidth: '34rem' }}>
          To run it, your entries go to our server, and drug names are shared with outside
          services: RxNorm (U.S. National Library of Medicine) to identify them, and Cohere
          and Groq to write explanations. Allergies you list are also sent to RxNorm, and if
          one matches, to Cohere and Groq. Groq also receives anything you type in the
          optional notes box. Don't enter names or other details that identify you.
        </p>

        <form onSubmit={handleSubmit} className="space-y-9">
          <CheckingField
            ref={checkingRef}
            value={draft.checking}
            onChange={(v) => setDraft((d) => ({ ...d, checking: v }))}
          />
          <TagInput
            ref={currentRef}
            label="Current medications"
            placeholder="e.g. warfarin"
            items={draft.current}
            canAdd={totalMedsCanAdd}
            limitMessage={`You can check up to ${MAX_MEDS_TOTAL} medications at a time. Remove one to add another.`}
            onChange={(items) => setDraft((d) => ({ ...d, current: items }))}
          />
          <TagInput
            ref={allergyRef}
            label="Known allergies or past reactions"
            placeholder="e.g. penicillin"
            items={draft.allergies}
            canAdd={() => draft.allergies.length < MAX_MEDS_TOTAL}
            limitMessage={`You can list up to ${MAX_MEDS_TOTAL} allergies at a time. Remove one to add another.`}
            onChange={(items) => setDraft((d) => ({ ...d, allergies: items }))}
          />
          <details>
            <summary className="field-label cursor-pointer mb-4" style={{ color: 'var(--ink-soft)' }}>Add context · optional</summary>
            <label htmlFor="check-notes" className="sr-only">Additional context</label>
            <textarea
              id="check-notes"
              rows={3}
              maxLength={600}
              placeholder="Past reactions or other context to help explain your results. Avoid identifying details."
              value={draft.notes}
              onChange={(e) => setDraft((d) => ({ ...d, notes: e.target.value }))}
              className="field w-full border rounded-lg px-3.5 py-2.5 text-[13.5px]"
              style={{ borderColor: 'var(--line)' }}
            />
          </details>

          {error && (
            <InlineAlert>{error}</InlineAlert>
          )}

          <div className="flex flex-col-reverse sm:flex-row items-start sm:items-center justify-between gap-6 pt-1">
            <p className="text-[13px] max-w-xs leading-relaxed" style={{ color: 'var(--ink-soft)' }}>
              Not reviewed by a pharmacist. Not a substitute for professional medical advice.
            </p>
            <button type="submit" className="label-tag text-white px-6 py-3.5 rounded-full whitespace-nowrap" style={{ background: 'var(--primary)' }}>
              Check now →
            </button>
          </div>
        </form>
      </div>
    </main>
  );
}
