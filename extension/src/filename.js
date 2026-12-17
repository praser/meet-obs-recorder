const pad = (n) => String(n).padStart(2, '0');

export function formatRecordingName(date, room) {
  const day = `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`;
  const time = `${pad(date.getHours())}-${pad(date.getMinutes())}`;
  return `${day} ${time} Meet ${room}`;
}
