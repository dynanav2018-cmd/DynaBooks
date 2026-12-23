import { useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { useApi } from '../../hooks/useApi'
import { useToast } from '../../hooks/useToast'
import { useCompany } from '../../hooks/useCompany'
import { fetchCompanies, createCompanyApi } from '../../api/companies'
import Button from '../../components/shared/Button'
import Modal from '../../components/shared/Modal'
import FormField, { Input, Select } from '../../components/shared/FormField'
import LoadingSpinner from '../../components/shared/LoadingSpinner'

const months = [
  'January', 'February', 'March', 'April', 'May', 'June',
  'July', 'August', 'September', 'October', 'November', 'December',
]

// Fiscal years are labelled by the calendar year they start in.
function currentFiscalYear(yearStart) {
  const today = new Date()
  return today.getMonth() + 1 >= yearStart ? today.getFullYear() : today.getFullYear() - 1
}

function emptyForm() {
  return { name: '', year_start: '1', start_year: String(currentFiscalYear(1)), locale: 'en_CA' }
}

// Current fiscal year plus next, back ten years for companies converting books.
function startYearOptions(yearStart) {
  const current = currentFiscalYear(yearStart)
  const years = []
  for (let y = current + 1; y >= current - 10; y--) years.push(y)
  return years
}

function fiscalYearRange(yearStart, startYear) {
  const start = new Date(startYear, yearStart - 1, 1)
  const end = new Date(startYear + 1, yearStart - 1, 0)
  const priorEnd = new Date(startYear, yearStart - 1, 0)
  const fmt = (d) => d.toLocaleDateString('en-CA', { year: 'numeric', month: 'short', day: 'numeric' })
  return { start: fmt(start), end: fmt(end), priorEnd: fmt(priorEnd) }
}

export default function CompanySelector() {
  const { data: companies, loading, refetch } = useApi(fetchCompanies)
  const { setCompany } = useCompany()
  const navigate = useNavigate()
  const toast = useToast()

  const [modalOpen, setModalOpen] = useState(false)
  const [form, setForm] = useState(emptyForm)
  const [creating, setCreating] = useState(false)

  const handleSelect = (company) => {
    setCompany(company.slug, company.name)
    navigate('/dashboard')
  }

  const handleCreate = async (e) => {
    e.preventDefault()
    setCreating(true)
    try {
      const newCompany = await createCompanyApi({
        name: form.name,
        year_start: parseInt(form.year_start),
        start_year: parseInt(form.start_year),
        locale: form.locale,
      })
      toast.success(`Company "${newCompany.name}" created`)
      setModalOpen(false)
      setForm(emptyForm())
      refetch()
    } catch (err) {
      toast.error(err.message)
    } finally {
      setCreating(false)
    }
  }

  if (loading) return <LoadingSpinner />

  return (
    <div className="min-h-screen bg-gray-50 flex items-center justify-center p-6">
      <div className="max-w-md w-full">
        <div className="text-center mb-8">
          <h1 className="text-3xl font-bold text-navy">DynaBooks</h1>
          <p className="text-gray-600 mt-2">Select a company to get started</p>
        </div>

        <div className="space-y-3">
          {companies?.map((c) => (
            <button
              key={c.slug}
              onClick={() => handleSelect(c)}
              className="w-full bg-white border border-gray-200 rounded-lg p-4 text-left hover:border-accent hover:shadow-sm transition-all"
            >
              <div className="font-semibold text-gray-800">{c.name}</div>
              <div className="text-xs text-gray-500 mt-1">
                Fiscal year starts {months[(c.year_start || 1) - 1]}
                {c.start_year ? <> &middot; Books from {months[(c.year_start || 1) - 1].slice(0, 3)} {c.start_year}</> : null}
                {' '}&middot; {c.locale}
              </div>
            </button>
          ))}
        </div>

        <div className="mt-6 text-center">
          <Button onClick={() => setModalOpen(true)}>Create New Company</Button>
        </div>

        <Modal open={modalOpen} onClose={() => setModalOpen(false)} title="Create New Company">
          <form onSubmit={handleCreate}>
            <FormField label="Company Name" required>
              <Input
                value={form.name}
                onChange={(e) => setForm({ ...form, name: e.target.value })}
                placeholder="e.g. Acme Corp"
                required
              />
            </FormField>
            <FormField label="Fiscal Year Start">
              <div className="flex gap-3">
                <Select
                  value={form.year_start}
                  onChange={(e) => setForm({
                    ...form,
                    year_start: e.target.value,
                    start_year: String(currentFiscalYear(parseInt(e.target.value))),
                  })}
                >
                  {months.map((m, i) => (
                    <option key={i + 1} value={i + 1}>{m}</option>
                  ))}
                </Select>
                <Select value={form.start_year} onChange={(e) => setForm({ ...form, start_year: e.target.value })}>
                  {startYearOptions(parseInt(form.year_start)).map((y) => (
                    <option key={y} value={y}>{y}</option>
                  ))}
                </Select>
              </div>
              {(() => {
                const r = fiscalYearRange(parseInt(form.year_start), parseInt(form.start_year))
                return (
                  <p className="text-xs text-gray-500 mt-1">
                    First fiscal year: {r.start} &ndash; {r.end}. Enter opening balances
                    from the {r.priorEnd} trial balance as a journal dated {r.start}.
                  </p>
                )
              })()}
            </FormField>
            <FormField label="Locale">
              <Input
                value={form.locale}
                onChange={(e) => setForm({ ...form, locale: e.target.value })}
                placeholder="en_CA"
              />
            </FormField>
            <div className="flex justify-end gap-3 mt-6">
              <Button variant="secondary" type="button" onClick={() => setModalOpen(false)}>Cancel</Button>
              <Button type="submit" disabled={creating}>
                {creating ? 'Creating...' : 'Create'}
              </Button>
            </div>
          </form>
        </Modal>
      </div>
    </div>
  )
}
