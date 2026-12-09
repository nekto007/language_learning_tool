(function () {
    const chartDays = window.PLAN_CHART_DAYS;
    const labels = chartDays.map(function (d) { return d.label; });
    const slotData = chartDays.map(function (d) { return d.slots_completed; });
    const canvas = document.getElementById('planStatsChart');
    if (!canvas || !window.Chart) return;
    const { color } = window.LLTChartTheme;

    new Chart(canvas, {
        type: 'bar',
        data: {
            labels: labels,
            datasets: [{
                label: 'Слоты выполнено',
                data: slotData,
                backgroundColor: ({dataIndex}) => {
                    const day = chartDays[dataIndex];
                    return color(day?.secured ? 'success-text' : day?.active ? 'brand-accent' : 'border-control');
                },
                borderRadius: 3,
                borderSkipped: false,
            }]
        },
        options: {
            responsive: true,
            plugins: {
                legend: { display: false },
                tooltip: {
                    callbacks: {
                        label: function (ctx) {
                            const d = chartDays[ctx.dataIndex];
                            let suffix = '';
                            if (d.secured) suffix = ' (выполнен)';
                            else if (d.active) suffix = ' (начат)';
                            return ctx.parsed.y + ' слотов' + suffix;
                        }
                    }
                }
            },
            scales: {
                x: {
                    ticks: {
                        maxRotation: 45,
                        minRotation: 0,
                        autoSkip: true,
                        maxTicksLimit: 10,
                        font: { size: 11 }
                    },
                    grid: { display: false }
                },
                y: {
                    beginAtZero: true,
                    ticks: { stepSize: 1, font: { size: 11 } },
                    grid: { color: () => color('border-subtle') }
                }
            }
        }
    });
})();
