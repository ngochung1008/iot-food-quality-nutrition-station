/**
 * Tiện ích phân trang tái sử dụng cho các bảng dữ liệu dài trên Frontend.
 */

export function paginateList(items, page, pageSize) {
  const list = Array.isArray(items) ? items : [];
  const size = Math.max(1, Number(pageSize) || 10);
  const total = list.length;
  const totalPages = Math.max(1, Math.ceil(total / size));
  const safePage = Math.min(Math.max(1, Number(page) || 1), totalPages);
  const start = (safePage - 1) * size;
  return {
    items: list.slice(start, start + size),
    page: safePage,
    pageSize: size,
    total,
    totalPages,
  };
}

export function renderPaginationBar(
  container,
  {
    page = 1,
    totalPages = 1,
    total = 0,
    unitLabel = "bản ghi",
    pageSize = 10,
    pageSizeOptions = null,
    onPageChange,
    onPageSizeChange,
  }
) {
  if (!container) return;
  const safePage = Math.min(Math.max(1, Number(page) || 1), Math.max(1, Number(totalPages) || 1));
  const safeTotalPages = Math.max(1, Number(totalPages) || 1);

  const sizeSelectHtml = Array.isArray(pageSizeOptions) && pageSizeOptions.length
    ? `
      <select class="select pg-size-select" style="min-height:34px; width:auto;">
        ${pageSizeOptions
          .map(
            (sz) => `<option value="${sz}" ${Number(pageSize) === Number(sz) ? "selected" : ""}>${sz} dòng/trang</option>`
          )
          .join("")}
      </select>
    `
    : "";

  container.innerHTML = `
    <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:10px; margin-top:12px; padding-top:10px; border-top:1px solid var(--border-light);">
      <div style="display:flex; align-items:center; gap:8px; flex-wrap:wrap;">
        <button type="button" class="btn btn-sm btn-outline pg-prev" ${safePage <= 1 ? "disabled" : ""}>« Trước</button>
        <span class="tabular-nums" style="font-size:14px; font-weight:600; color:var(--text-secondary);">
          Trang ${safePage} / ${safeTotalPages} (Tổng ${Number(total || 0).toLocaleString("vi-VN")} ${unitLabel})
        </span>
        <button type="button" class="btn btn-sm btn-outline pg-next" ${safePage >= safeTotalPages ? "disabled" : ""}>Sau »</button>
      </div>
      ${sizeSelectHtml}
    </div>
  `;

  container.querySelector(".pg-prev")?.addEventListener("click", () => {
    if (safePage > 1 && onPageChange) onPageChange(safePage - 1);
  });
  container.querySelector(".pg-next")?.addEventListener("click", () => {
    if (safePage < safeTotalPages && onPageChange) onPageChange(safePage + 1);
  });
  container.querySelector(".pg-size-select")?.addEventListener("change", (e) => {
    if (onPageSizeChange) onPageSizeChange(Number(e.target.value));
  });
}
