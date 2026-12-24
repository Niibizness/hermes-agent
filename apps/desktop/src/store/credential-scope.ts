import { backendScopeKey } from '@hermes/shared'
import { activeGatewayConnectionId } from '@/store/gateway'
import type { OnboardingScope } from '@/store/onboarding-scope'
import { $activeGatewayProfile } from '@/store/profile'

export export type CredentialOwner = string | null | (OnboardingScope & { targetProfile?: string })

export function credentialScope(owner?: CredentialOwner): OnboardingScope {
  // A bare profile identifies a profile-only socket even when a registry connection is in front.
  if (typeof owner === 'string') {
    return { connectionId: null, profile: owner }
  }
  return owner
    ? { connectionId: owner.connectionId ?? null, profile: owner.targetProfile || owner.profile }
    : { connectionId: activeGatewayConnectionId(), profile: $activeGatewayProfile.get() }
}

export function credentialOwnerKey(owner?: CredentialOwner) {
  const { connectionId, profile } = credentialScope(owner)
  return backendScopeKey(connectionId, profile)
}

