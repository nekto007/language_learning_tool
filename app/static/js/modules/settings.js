const moduleStatus = document.getElementById('module-status');

document.querySelectorAll('[data-module-id]').forEach((control) => {
    control.addEventListener('change', async () => {
        const enabled = control.checked;
        control.disabled = true;
        moduleStatus.hidden = true;

        try {
            const response = await fetch(`/modules/api/modules/${control.dataset.moduleId}/toggle`, {
                method: 'POST',
                headers: {
                    'Content-Type': 'application/json',
                    'X-CSRFToken': document.querySelector('meta[name="csrf-token"]')?.content || '',
                },
            });
            const data = await response.json();
            if (!data.success) {
                throw new Error(data.error || 'Ошибка при изменении модуля');
            }
            moduleStatus.textContent = data.enabled ? 'Модуль включен' : 'Модуль отключен';
            moduleStatus.hidden = false;
            setTimeout(() => location.reload(), 1500);
        } catch (error) {
            control.checked = !enabled;
            control.disabled = false;
            moduleStatus.textContent = error.message || 'Произошла ошибка при обновлении модуля';
            moduleStatus.hidden = false;
        }
    });
});
