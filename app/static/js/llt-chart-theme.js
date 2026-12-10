(() => {
    const admin = document.currentScript?.hasAttribute('data-admin-chart-theme');

    function color(role, opacity = 1) {
        const styles = getComputedStyle(document.documentElement);
        if (opacity === 1) return styles.getPropertyValue(`--llt-${role}`).trim();
        return `rgba(${styles.getPropertyValue(`--llt-${role}-rgb`).trim()}, ${opacity})`;
    }

    function series(roles, opacity = 1) {
        return ({ dataIndex = 0 }) => color(roles[dataIndex % roles.length] ?? 'text-secondary', opacity);
    }

    function apply() {
        if (!window.Chart) return;
        Chart.defaults.color = color('text-secondary');
        Chart.defaults.borderColor = color('border-subtle');
        Chart.defaults.font.family = color('font-sans');
        if (admin) {
            Object.assign(Chart.defaults.plugins.tooltip, {
                backgroundColor: color('surface-accent'),
                titleColor: color('text-primary'),
                bodyColor: color('text-primary'),
                footerColor: color('text-secondary'),
                borderColor: color('border-control'),
                borderWidth: 1,
            });
        }
        document.querySelectorAll('canvas').forEach(canvas => Chart.getChart(canvas)?.update('none'));
    }

    window.LLTChartTheme = { color, series };
    apply();
    new MutationObserver(apply).observe(document.documentElement, {
        attributes: true, attributeFilter: ['data-theme'],
    });
})();
