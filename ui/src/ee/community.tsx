"use client";

import type { FC, ReactNode } from "react";

import type { RoleInfo } from "@/client/types.gen";
import { PageSection } from "@/components/layout/PageLayout";
import { ENTERPRISE_UPGRADE_DOC_URL } from "@/constants/documentation";
import { useAccess } from "@/context/AccessContext";
import { useCopy } from "@/i18n/LocaleProvider";
import { roleLabel } from "@/lib/access/permissions";

/** Community edition surfaces. The Enterprise build overlays this entry point. */
export function EnterpriseNotice({ children }: { children: ReactNode }) {
    const copy = useCopy();
    const { access } = useAccess();
    if (access?.deployment_mode !== "oss") return null;

    return <div className="space-y-1 text-sm">
        <p>{children}</p>
        <p className="text-muted-foreground">
            {copy("This install runs the Community edition.")}{" "}
            <a href={ENTERPRISE_UPGRADE_DOC_URL} target="_blank" rel="noreferrer" className="underline underline-offset-4">
                {copy("Upgrade it to Dograh Enterprise")}
            </a>{" "}
            {copy("with a licence key.")}
        </p>
    </div>;
}

export const InvitationsSection: FC<{ roles: RoleInfo[] | null }> = () => {
    const copy = useCopy();
    return (
        <PageSection title={copy("Invitations")}>
            <EnterpriseNotice>{copy("Inviting members is included in Dograh Enterprise.")}</EnterpriseNotice>
        </PageSection>
    );
};

export const AcceptInvitation: FC<{ token: string }> = () => {
    const copy = useCopy();
    return (
        <div className="space-y-2 text-center">
            <h1 className="text-2xl font-semibold tracking-tight">{copy("Workspace invitation")}</h1>
            <p className="text-sm leading-6 text-muted-foreground">
                {copy("This installation needs Dograh Enterprise to accept workspace invitations.")}
            </p>
        </div>
    );
};

export const CreateWorkspaceDialog: FC<{
    open: boolean;
    onOpenChange: (open: boolean) => void;
}> = () => null;

export function MemberRoleSelect(props: {
    value: string; roles: RoleInfo[]; onChange: (value: string) => void; disabled?: boolean; ariaLabel?: string;
}) {
    return <span>{roleLabel(props.value)}</span>;
}

/** Role changes are an Enterprise route; Community shows roles as text. */
export const changeMemberRole: (userId: number, role: string) => Promise<{ error?: unknown }> =
    async () => ({ error: { detail: "Changing roles is included in Dograh Enterprise." } });

export function LicenseSection() {
    const copy = useCopy();
    const { access } = useAccess();
    if (access?.deployment_mode !== "oss") return null;

    return (
        <div id="licence" className="scroll-mt-24">
            <PageSection title={copy("Licence")}>
                <p className="text-sm">{copy("This installation runs Dograh Community. To activate Dograh Enterprise, follow the")}{" "}
                    <a href={ENTERPRISE_UPGRADE_DOC_URL} target="_blank" rel="noreferrer" className="underline underline-offset-4">
                        {copy("Enterprise upgrade guide")}
                    </a>.
                </p>
            </PageSection>
        </div>
    );
}

export const LiveCallsLayout: FC<{ children: ReactNode }> = ({ children }) => <>{children}</>;

export const LiveCalls: FC<{ runId?: number }> = () => {
    const copy = useCopy();
    return <EnterpriseNotice>{copy("Live call monitoring is included in Dograh Enterprise.")}</EnterpriseNotice>;
};
