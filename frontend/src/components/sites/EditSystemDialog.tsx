import { useEffect, useState } from "react";
import { errorDetail } from "../../api/client";
import { useAudioProfiles, useSetSystemRr, useUpdateSystem } from "../../api/hooks";
import type { SystemInfo, SystemPatch } from "../../api/types";
import { HELP } from "../../help/help";
import { toast } from "../../state/toasts";
import { Button } from "../ui/Button";
import { Dialog } from "../ui/Dialog";
import { Field, inputClass, TextArea, TextInput } from "../ui/Field";
import { Select } from "../ui/Select";
import { Switch } from "../ui/Switch";

/** The "no default profile" option: a Select cannot hold an empty-string value. */
const NO_AUDIO_PROFILE = "0";

/**
 * The two fields on a system that are ours to choose, and the RadioReference mapping.
 *
 * `wacn`, `system_id`, `nac` and `protocol` are missing on purpose, for the same reason a
 * site's `nac`/`rfss`/`lra` are: they are what the control channel announced about itself,
 * filled from what the recorder heard, and editing them by hand would be editing the
 * archive's record of what the air said.
 *
 * `trunked` is the exception to that rule and belongs with the name: it is a *judgement*
 * about what the protocol string means rather than something the control channel
 * announced, and Broadcastify Calls will not publish a system that is not trunked. Left on
 * "from the protocol" it is derived (`is_trunked`); set either way it is the last word.
 *
 * The RadioReference id is saved through its own endpoint rather than the patch, because
 * it is an admin escape hatch rather than an edit — it overrides the `RR_SYSTEMS`
 * environment mapping and decides what the nightly sync pulls — and until now nothing in
 * the app called it at all: the channel audit told operators to map a system and offered
 * no way to do it.
 *
 * The transcription settings and the default audio profile are the system's own too
 * (docs/STT.md): an airband or conventional system shares nothing with the trunked
 * network beside it, so its prompt, its vocabulary and its noise are set here, once,
 * rather than talkgroup by talkgroup. All of them blank is the archive-wide behaviour.
 *
 * The **export destinations** are this system's own Broadcastify Calls account and OpenMHz
 * system. A conventional system reaches either service only through one of these — the
 * global accounts are the trunked system's — and a trunked system uses the global account
 * unless it sets its own. They are credentials, so they are admin-only like the global
 * ones, and the two keys are write-only: the API says whether one is set, never what it is.
 * An empty key box means "keep what is stored", and Clear is the only way to remove one.
 */
export function EditSystemDialog({
  system,
  open,
  onOpenChange,
  canMapRr,
}: {
  system: SystemInfo | null;
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** Mapping is admin-only; a writer may still rename. */
  canMapRr: boolean;
}) {
  const update = useUpdateSystem();
  const setRr = useSetSystemRr();
  const profiles = useAudioProfiles(open);
  const [draft, setDraft] = useState<SystemInfo | null>(system);
  // The two write-only keys: `undefined` = untouched (not sent), a string = replace,
  // `null` = clear.
  const [keys, setKeys] = useState<{ bcfy?: string | null; openmhz?: string | null }>({});

  useEffect(() => {
    setDraft(system);
    setKeys({});
  }, [system]);

  if (!draft || !system) return null;

  const set = <K extends keyof SystemInfo>(key: K, value: SystemInfo[K]) =>
    setDraft((previous) => (previous ? { ...previous, [key]: value } : previous));

  const rrChanged = draft.rr_system_id !== system.rr_system_id;

  const destinations = (): Partial<SystemPatch> => {
    // Admin only, and only what moved, so a writer's rename never touches credentials and
    // an untouched key is never overwritten.
    if (!canMapRr) return {};
    const out: Partial<SystemPatch> = {};
    const text = (value: string | null | undefined) => value?.trim() || null;
    if (text(draft.bcfy_system_id) !== text(system.bcfy_system_id))
      out.bcfy_system_id = text(draft.bcfy_system_id);
    if (text(draft.openmhz_short_name) !== text(system.openmhz_short_name))
      out.openmhz_short_name = text(draft.openmhz_short_name);
    if (keys.bcfy === null || keys.bcfy?.trim())
      out.bcfy_api_key = keys.bcfy === null ? null : keys.bcfy.trim();
    if (keys.openmhz === null || keys.openmhz?.trim())
      out.openmhz_api_key = keys.openmhz === null ? null : keys.openmhz.trim();
    return out;
  };

  const save = async () => {
    try {
      await update.mutateAsync({
        id: draft.id,
        patch: {
          name: draft.name.trim(),
          description: draft.description,
          trunked: draft.trunked,
          stt_prompt_lead: draft.stt_prompt_lead,
          stt_vocabulary: draft.stt_vocabulary,
          stt_global_vocabulary: draft.stt_global_vocabulary,
          stt_hotwords: draft.stt_hotwords,
          default_audio_profile_id: draft.default_audio_profile_id,
          ...destinations(),
        },
      });
      // Second, and only when it moved: the mapping is a different endpoint with a
      // different permission, and a writer who cannot map must still be able to rename.
      if (rrChanged) {
        await setRr.mutateAsync({ id: draft.id, rrId: draft.rr_system_id });
      }
      toast("System saved", { tone: "success" });
      onOpenChange(false);
    } catch (error) {
      toast("Could not save the system", {
        tone: "error",
        body: errorDetail(error),
      });
    }
  };

  return (
    <Dialog
      open={open}
      onOpenChange={onOpenChange}
      title={`Edit ${system.name}`}
      description="The name, the description and the RadioReference mapping are yours to set; what the control channel announces about itself is filled from what the recorder heard."
      footer={
        <>
          <Button tip={HELP["systems.edit.cancel"]} size="sm" onClick={() => onOpenChange(false)}>
            Cancel
          </Button>
          <Button
            tip={HELP["systems.edit.save"]}
            size="sm"
            variant="primary"
            disabled={update.isPending || setRr.isPending || draft.name.trim() === ""}
            onClick={() => void save()}
          >
            Save
          </Button>
        </>
      }
    >
      <div className="grid gap-3 sm:grid-cols-2">
        <Field label="Name" help="systems.edit.name">
          {(id) => (
            <TextInput
              id={id}
              value={draft.name}
              onChange={(event) => set("name", event.target.value)}
              placeholder="Example Network"
            />
          )}
        </Field>
        <Field
          label="RR system id"
          help="systems.edit.rrSystemId"
          hint={canMapRr ? undefined : "Mapping a system to RadioReference needs an admin account."}
        >
          {(id) => (
            <TextInput
              id={id}
              type="number"
              min={1}
              disabled={!canMapRr}
              value={draft.rr_system_id ?? ""}
              onChange={(event) =>
                set("rr_system_id", event.target.value === "" ? null : Number(event.target.value))
              }
              placeholder="not mapped"
            />
          )}
        </Field>
        <Field label="Trunked system" help="systems.edit.trunked">
          {() => (
            <Select
              value={draft.trunked === null ? "auto" : draft.trunked ? "yes" : "no"}
              onValueChange={(next) => set("trunked", next === "auto" ? null : next === "yes")}
              options={[
                {
                  value: "auto",
                  label: `from the protocol (${draft.is_trunked ? "trunked" : "not trunked"})`,
                },
                { value: "yes", label: "yes — trunked" },
                { value: "no", label: "no — conventional" },
              ]}
              ariaLabel="Trunked system"
              tip={HELP["systems.edit.trunked"]}
              className="w-full"
            />
          )}
        </Field>
        <Field label="Description" help="systems.edit.description" className="sm:col-span-2">
          {(id) => (
            <TextArea
              id={id}
              rows={3}
              value={draft.description ?? ""}
              onChange={(event) => set("description", event.target.value || null)}
              placeholder="Who runs this system, and what it covers."
            />
          )}
        </Field>
      </div>
      <h3 className="mt-4 mb-2 text-xs font-semibold text-ink">Transcription and audio</h3>
      <div className="grid gap-3 sm:grid-cols-2">
        <Field label="Prompt lead" help="systems.edit.sttPromptLead">
          {(id) => (
            <TextInput
              id={id}
              value={draft.stt_prompt_lead ?? ""}
              onChange={(event) => set("stt_prompt_lead", event.target.value || null)}
              placeholder="public safety radio traffic"
            />
          )}
        </Field>
        <Field label="Default audio profile" help="systems.edit.defaultAudioProfile">
          {() => (
            <Select
              value={
                draft.default_audio_profile_id === null
                  ? NO_AUDIO_PROFILE
                  : String(draft.default_audio_profile_id)
              }
              onValueChange={(value) =>
                set("default_audio_profile_id", value === NO_AUDIO_PROFILE ? null : Number(value))
              }
              options={[
                { value: NO_AUDIO_PROFILE, label: "— none —" },
                ...(profiles.data ?? []).map((profile) => ({
                  value: String(profile.id),
                  label: profile.name,
                })),
              ]}
              ariaLabel="Default audio profile"
              tip={HELP["systems.edit.defaultAudioProfile"]}
              className="w-full"
            />
          )}
        </Field>
        <Field label="Vocabulary" help="systems.edit.sttVocabulary" className="sm:col-span-2">
          {(id) => (
            <TextArea
              id={id}
              rows={2}
              value={draft.stt_vocabulary ?? ""}
              onChange={(event) => set("stt_vocabulary", event.target.value || null)}
              placeholder="Terms this system's traffic uses, separated by commas or lines"
            />
          )}
        </Field>
        <Field label="Hotwords" help="systems.edit.sttHotwords">
          {(id) => (
            <TextInput
              id={id}
              value={draft.stt_hotwords ?? ""}
              onChange={(event) => set("stt_hotwords", event.target.value || null)}
              placeholder="only sent to backends with hotwords on"
            />
          )}
        </Field>
        <div className="flex items-end pb-1">
          <Switch
            checked={draft.stt_global_vocabulary}
            onCheckedChange={(checked) => set("stt_global_vocabulary", checked)}
            label="Mix in the archive-wide vocabulary"
            tip={HELP["systems.edit.sttGlobalVocabulary"]}
          />
        </div>
      </div>
      <fieldset className="mt-4 border-t border-line pt-3">
        <legend className="pr-2 text-xs font-medium text-ink">Export destinations</legend>
        <p className="mb-2 text-[11px] leading-snug text-muted">
          {HELP["systems.edit.destinations"]}
          {canMapRr ? null : " — editing them needs an admin account."}
        </p>
        <div className="grid gap-3 sm:grid-cols-2">
          <Field label="Broadcastify Calls system id" help="systems.edit.bcfySystemId">
            {(id) => (
              <TextInput
                id={id}
                disabled={!canMapRr}
                value={draft.bcfy_system_id ?? ""}
                onChange={(event) => set("bcfy_system_id", event.target.value)}
                placeholder="global account"
              />
            )}
          </Field>
          <SecretField
            label="Broadcastify Calls API key"
            help="systems.edit.bcfyApiKey"
            stored={system.bcfy_api_key_set}
            value={keys.bcfy}
            disabled={!canMapRr}
            onChange={(next) => setKeys((current) => ({ ...current, bcfy: next }))}
          />
          <Field label="OpenMHz short name" help="systems.edit.openmhzShortName">
            {(id) => (
              <TextInput
                id={id}
                disabled={!canMapRr}
                value={draft.openmhz_short_name ?? ""}
                onChange={(event) => set("openmhz_short_name", event.target.value)}
                placeholder="global system"
              />
            )}
          </Field>
          <SecretField
            label="OpenMHz API key"
            help="systems.edit.openmhzApiKey"
            stored={system.openmhz_api_key_set}
            value={keys.openmhz}
            disabled={!canMapRr}
            onChange={(next) => setKeys((current) => ({ ...current, openmhz: next }))}
          />
        </div>
      </fieldset>
      <p className="mt-3 text-[11px] text-ink-2">
        {system.wacn === null && system.system_id === null
          ? "Nothing has announced a WACN or system id for this system yet."
          : `WACN ${system.wacn ?? "—"} · system ${system.system_id ?? "—"} · ${system.protocol ?? "protocol unknown"}`}
      </p>
    </Dialog>
  );
}

/**
 * A write-only key: the box is always empty (the API never returns the value), the
 * placeholder says whether one is stored, and Clear is an explicit removal — `null` on
 * save — rather than "an empty box", which means "keep it".
 */
function SecretField({
  label,
  help,
  stored,
  value,
  disabled,
  onChange,
}: {
  label: string;
  help: "systems.edit.bcfyApiKey" | "systems.edit.openmhzApiKey";
  stored: boolean;
  value: string | null | undefined;
  disabled: boolean;
  onChange: (next: string | null | undefined) => void;
}) {
  const placeholder =
    value === null ? "will be cleared on save" : stored ? "set — type to replace" : "not set";
  return (
    <Field label={label} help={help}>
      {(id) => (
        <div className="flex items-center gap-2">
          <input
            id={id}
            type="password"
            autoComplete="new-password"
            disabled={disabled}
            placeholder={placeholder}
            value={value ?? ""}
            onChange={(event) => onChange(event.target.value === "" ? undefined : event.target.value)}
            className={inputClass}
          />
          {stored || value ? (
            <Button
              tip={`Remove the stored key on save (${label})`}
              aria-label={`Clear ${label}`}
              size="sm"
              disabled={disabled || value === null}
              onClick={() => onChange(null)}
            >
              Clear
            </Button>
          ) : null}
        </div>
      )}
    </Field>
  );
}
