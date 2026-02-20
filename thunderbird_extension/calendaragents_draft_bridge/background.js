const HOST_NAME = "calendaragents_thunderbird_bridge";
const RECONNECT_DELAY_MS = 2000;
const ALLOW_CUSTOM_HEADERS = false;

let port = null;

function decodeBase64(data) {
  const binary = atob(data || "");
  const bytes = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i += 1) {
    bytes[i] = binary.charCodeAt(i);
  }
  return bytes;
}

async function findIdentityId(identityEmail) {
  if (!identityEmail) {
    return null;
  }
  const accounts = await browser.accounts.list();
  const target = identityEmail.toLowerCase();
  for (const account of accounts) {
    for (const identity of account.identities || []) {
      if ((identity.email || "").toLowerCase() === target) {
        return identity.id;
      }
    }
  }
  return null;
}

function normalizeCustomHeaders(headers) {
  if (!headers) {
    return null;
  }
  if (Array.isArray(headers)) {
    return headers;
  }
  if (typeof headers === "object") {
    return Object.entries(headers).map(([name, value]) => ({ name, value }));
  }
  return null;
}

async function addAttachments(tabId, attachments) {
  if (!Array.isArray(attachments) || attachments.length === 0) {
    return;
  }
  for (const attachment of attachments) {
    try {
      const contentType = attachment.contentType || "application/octet-stream";
      const bytes = decodeBase64(attachment.dataBase64 || "");
      const filename = attachment.filename || "attachment";
      if (typeof File !== "function") {
        console.error("File API not available; skipping attachment", filename);
        continue;
      }
      const file = new File([bytes], filename, { type: contentType });
      await browser.compose.addAttachment(tabId, { file, name: filename });
    } catch (err) {
      console.error("Failed to add attachment", attachment, err);
    }
  }
}

async function handleDraft(message) {
  if (!message || message.type !== "draft") {
    return;
  }
  console.info("Draft request", {
    stream: message.stream || null,
    identityEmail: message.identityEmail || null,
    subject: message.subject || "",
  });
  const details = {
    isPlainText: true,
    plainTextBody: message.plainTextBody || "",
  };

  if (message.to) {
    details.to = message.to;
  }
  if (message.cc) {
    details.cc = message.cc;
  }
  if (message.bcc) {
    details.bcc = message.bcc;
  }
  if (message.subject) {
    details.subject = message.subject;
  }

  const identityId = await findIdentityId(message.identityEmail);
  if (identityId) {
    details.identityId = identityId;
  } else if (message.identityEmail) {
    console.warn("Identity not found, using default", message.identityEmail);
  }

  if (ALLOW_CUSTOM_HEADERS) {
    const customHeaders = normalizeCustomHeaders(message.customHeaders);
    if (customHeaders && customHeaders.length) {
      details.customHeaders = customHeaders;
    }
  } else if (message.customHeaders && message.customHeaders.length) {
    console.warn("Skipping custom headers for draft save", message.customHeaders.length);
  }

  const tab = await browser.compose.beginNew(details);
  if (Array.isArray(message.attachments) && message.attachments.length) {
    if (message.messageType === "COMMIT") {
      await addAttachments(tab.id, message.attachments);
    } else {
      console.warn("Skipping attachments for non-commit draft", message.attachments.length);
    }
  }
  await new Promise((resolve) => setTimeout(resolve, 200));
  try {
    await browser.compose.saveMessage(tab.id, { mode: "draft" });
  } catch (err) {
    console.error("Draft save failed", err);
    if (port) {
      port.postMessage({
        type: "draft_error",
        stream: message.stream || null,
        identityEmail: message.identityEmail || null,
        error: String(err),
      });
    }
    return;
  }
  await browser.tabs.remove(tab.id);
  if (port) {
    port.postMessage({ type: "draft_saved", stream: message.stream || null });
  }
}

function connect() {
  try {
    port = browser.runtime.connectNative(HOST_NAME);
    port.onMessage.addListener((msg) => {
      handleDraft(msg).catch((err) => {
        console.error("Draft handling failed", err);
      });
    });
    port.onDisconnect.addListener(() => {
      port = null;
      setTimeout(connect, RECONNECT_DELAY_MS);
    });
  } catch (err) {
    port = null;
    setTimeout(connect, RECONNECT_DELAY_MS);
  }
}

connect();
