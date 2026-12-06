function clustered(): boolean {
  const path = window.location.pathname;
  return path.startsWith('/talk') || path.startsWith('/service');
}

export function customerHome(): string {
  return clustered() ? '/talk' : '/';
}

export function customerConversation(id: string): string {
  return clustered() ? `/talk/c/${id}` : `/c/${id}`;
}

export function agentHome(): string {
  return clustered() ? '/service' : '/agent';
}

export function agentConversation(id: string): string {
  return clustered() ? `/service/c/${id}` : `/agent/c/${id}`;
}
