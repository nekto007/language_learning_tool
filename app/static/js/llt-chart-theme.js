(() => {
    function color(role, opacity = 1) {
        const styles = getComputedStyle(document.documentElement);
        if (opacity === 1) return styles.getPropertyValue(`--llt-${role}`).trim();
        return `rgba(${styles.getPropertyValue(`--llt-${role}-rgb`).trim()}, ${opacity})`;
    }

    function apply() {
        if (!window.Chart) return;
        Chart.defaults.color = color('text-secondary');
        Chart.defaults.borderColor = color('border-subtle');
        Chart.defaults.font.family = color('font-sans');
        document.querySelectorAll('canvas').forEach(canvas => Chart.getChart(canvas)?.update('none'));
    }

    window.LLTChartTheme = { color };
    apply();
    new MutationObserver(apply).observe(document.documentElement, {
        attributes: true, attributeFilter: ['data-theme'],
    });
})();
