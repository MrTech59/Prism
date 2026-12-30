# Privacy notice template

> **Publication checklist:** This is a starter template for an operator running a hosted Prism service. It is not a completed privacy notice or legal advice. Replace every `[PLACEHOLDER]`, verify every statement against the actual deployment, and obtain appropriate legal review before publishing. Do not publish this file unchanged.
>
> Prism is self-hostable software. If you run your own instance, the operator of that instance—not automatically the Prism project author—is generally responsible for deciding how personal data is processed and for providing the applicable privacy information.

**Last updated:** [DATE]  
**Service:** [SERVICE NAME AND URL]  
**Controller / operator:** [LEGAL NAME AND CONTACT DETAILS]  
**Privacy contact:** [EMAIL OR OTHER CONTACT METHOD]

## 1. Who is responsible for your information?

For the hosted service at [SERVICE URL], the data controller is [LEGAL NAME], of [POSTAL ADDRESS / REGISTERED ADDRESS]. Contact [PRIVACY EMAIL] with privacy questions or requests.

If you use a Prism instance operated by somebody else, contact that operator for its privacy notice and data-handling practices.

## 2. Information the service may process

Depending on the features enabled by the operator and used by you, Prism may process:

- **Account and authentication data:** usernames or email addresses if collected by the operator, password hashes, session-token hashes, account roles, invitations and login/session records.
- **User content:** prompts, assistant responses, conversation titles and history, project names, saved memory, and scheduled-task content.
- **Uploads:** files and associated metadata, including images, PDFs and other documents.
- **Voice data:** audio submitted for speech recognition and text or audio generated for voice features.
- **Operational and security data:** IP addresses and request/security logs where collected by the hosting environment, rate-limit events, audit findings and service diagnostics.
- **Configuration and integration data:** model-provider credentials, MCP connection configuration, and optional integration credentials such as Telegram or parcel-tracking API keys. These should be treated as secrets.

The operator must remove categories that are not collected and add any categories introduced by local modifications, hosting infrastructure, analytics or other integrations.

## 3. Why information is used

The operator may use the information above to:

- create and secure accounts and sessions;
- provide chat, model routing, memory, document search, voice and other requested features;
- store and display conversations, projects, uploads and scheduled-task results;
- connect to external model providers and integrations when a feature requires it;
- prevent abuse, investigate security incidents and maintain the service;
- meet legal obligations.

The operator must identify the applicable UK GDPR lawful basis for each purpose, such as performance of a contract, legitimate interests, consent or legal obligation, where applicable. Do not assume one basis covers every purpose.

## 4. Data flows and external providers

Self-hosting does not mean all processing stays on the operator's machine.
Actual data flows depend on enabled features and configuration. Verify the
deployment's provider settings and network routes before publishing a
notice. This inventory is a starting point, not a claim that every instance
uses every provider.

| Feature / destination | Data that may leave the Prism host | Operator action |
|---|---|---|
| NVIDIA NIM or another model API | Prompts, selected conversation context, image attachments and other request content sent for inference | Name the exact service, account, region, retention terms and transfer safeguards. |
| NVIDIA NIM ASR | Audio submitted for transcription and request metadata | Identify the configured endpoint and review its current data terms. |
| Telegram | Notification text, bot commands, chat identifiers and related metadata | Disclose the bot, purpose, recipients and external retention. |
| Package tracking provider | Tracking number and fields required to query the shipment | Identify only the provider actually configured. |
| MCP servers and browser automation | Tool arguments, URLs, page content, screenshots, files or other data the tool can access | Inventory each server, operator, permissions, location and onward sharing. |
| Hosting, DNS, reverse proxy, email, monitoring and backups | Network metadata, account data, logs, database or backup contents as applicable | Name actual infrastructure providers and explain their role, location and retention. |

Document embeddings/RAG are designed to run locally using the configured
embedding model, but verify any modified embedding provider or download
path. Piper text-to-speech is local when enabled; speech recognition may
use an external NVIDIA NIM ASR endpoint. Downloading model and voice assets
may contact their hosting platforms even when inference is local.

## 4.1 Provider and international-transfer details

- **NVIDIA NIM:** prompts, conversation context and image content sent for model inference, where the operator configures NVIDIA NIM.
- **Telegram:** notification content and chat identifiers sent when Telegram notifications or the bot are enabled.
- **lastscanned.com / package.place:** parcel tracking numbers submitted to the relevant tracking service when package tracking is used.
- **Configured MCP servers and other model providers:** information required by the tools or providers selected by the operator. MCP tools may access or transmit data according to their configuration and permissions.
- **Hosting, email, monitoring or backup providers:** [LIST THE ACTUAL PROVIDERS AND WHAT THEY RECEIVE].

The operator must check each provider's current terms, privacy documentation, retention practices, processing role and international-transfer arrangements. List only providers actually used by this deployment, their locations, and applicable safeguards. For each provider, document whether the operator acts as controller or processor, whether the provider is a processor or independent controller, sub-processors, international transfers and contractual safeguards. Check retention and model-training policies directly; do not assume prompts are never retained or used for service improvement.

## 5. Where information is stored and how long it is kept

Prism can store account records, conversations, uploads, memory, projects, notifications, usage records and scheduled-task data in its configured database and storage directories. The hosting operator may also hold backups and infrastructure logs.

**Retention schedule for this deployment:**

| Data | Retention period | Deletion / expiry method |
|---|---|---|
| Account and session records | [PERIOD] | [METHOD] |
| Conversations, projects and memory | [PERIOD] | [METHOD] |
| Uploaded files | [PERIOD] | [METHOD] |
| Voice input / generated audio | [PERIOD] | [METHOD] |
| Security and server logs | [PERIOD] | [METHOD] |
| Backups | [PERIOD AND BACKUP CYCLE] | [METHOD] |

Do not leave placeholders in a published notice. Explain whether deleted data remains temporarily in backups, logs or provider systems, and when those copies are removed.

## 6. Your rights

Depending on the circumstances, UK data-protection law may give you rights to access, correct, erase or restrict the use of your personal information, object to certain processing, and receive or transfer certain information. Where processing is based on consent, you may withdraw it. You may also complain to the Information Commissioner's Office (ICO).

Contact [PRIVACY CONTACT] to make a request. The operator may need to verify your identity and may have lawful reasons to retain some information.

## 7. Security

Prism includes security controls described in [the Security Guide](security.md), but no software or internet service can guarantee absolute security. The operator is responsible for secure deployment, HTTPS, access controls, secrets management, backups, updates, host security and the configuration of external integrations. Do not advertise the service as “100% secure” or “100% private”.

## 8. Children

[STATE WHETHER THE SERVICE IS INTENDED FOR CHILDREN, ANY AGE LIMITS, AND HOW THE OPERATOR HANDLES CHILDREN'S DATA. Do not add an age restriction unless the operator actually enforces it.]

## 9. Changes

The operator may update this notice when its processing changes. State the effective date above and explain how material changes will be communicated: [METHOD].

## 10. Contact and complaints

Privacy contact: [EMAIL / POSTAL ADDRESS]  
ICO: https://ico.org.uk/make-a-complaint/
