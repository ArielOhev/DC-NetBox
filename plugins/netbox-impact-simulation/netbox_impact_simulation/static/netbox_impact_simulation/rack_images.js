/* The "Device images" checkbox in the toolbar of the rack editor. It only switches a
   class; the pictures themselves are CSS, so they follow every drag by themselves. */
document.addEventListener("DOMContentLoaded", () => {
  const editor = document.getElementById("rd-editor");
  const neighbour = editor?.querySelector("[data-rd-bank-zones]")?.closest("label");
  if (!neighbour) return;

  const KEY = "rackEditorDeviceImages";
  const read = () => {
    try {
      return localStorage.getItem(KEY) !== "0";
    } catch {
      return true;
    }
  };

  const label = document.createElement("label");
  label.className = "nbx-rd-filter";
  label.title = "Show the pictures of the device types. The power heatmap hides them.";
  const box = document.createElement("input");
  box.type = "checkbox";
  box.id = "rack-editor-images";
  box.checked = read();
  label.append(box, "Device images");
  neighbour.after(label);

  const apply = () => editor.classList.toggle("rack-images", box.checked);
  box.addEventListener("change", () => {
    apply();
    try {
      localStorage.setItem(KEY, box.checked ? "1" : "0");
    } catch {
      /* Only the choice is not remembered. */
    }
  });
  apply();
});
